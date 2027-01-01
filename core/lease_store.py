#!/usr/bin/env python3
"""lease_store — STO-2 and GOV-6 on `control.db`: run leases, slots, one writer.

The store behind the frozen `LeaseStore` protocol (`core/interfaces.py`) on the
`leases`, `lease_processes` and `slot_leases` tables (`core/state_schema.py`).
Nothing here invents a second rule:

  * **One holder per scope** is the schema's unique index and its
    `BEFORE INSERT` trigger (`leases_one_holder`), so a suite and an A/B run on
    one scope exclude each other, a repo key is case-insensitive, and the
    conflict is refused whatever statement or conflict clause a caller uses.
    This module never pre-checks and hopes: it inserts, and maps the conflict.
    A **worktree** is keyed by its folder as well (see below), because two
    leases that spell one folder differently are one folder.
  * **Expired is a fact about `ends_at`, never a second stored state.** A lease
    past its end keeps `state='held'` (so the scope stays taken, which is what
    GOV-6 counts and what the sweeper's lease map needs) until `reclaim`,
    `release`, `release_overdue` or `reclaim_slot` ends it.
  * **Liveness is 4.3a item 6**: the Windows pid plus its creation time. A
    number that has been reused is another process; `created_at is None` never
    compares equal, which is how "unreadable = held" is expressed; a creation
    time of the wrong shape for a running pid is unreadable too; and any
    `OpenProcess` failure other than "no such process" is unreadable, so an
    error never reads as "dead". A recorded process's **living descendants**
    count as living (a grandchild outlives its parent).
  * **One time format, UTC with an explicit `Z`.** No local time, so no
    daylight-saving change can move an expiry, and a clock set back does not
    free a lease. A recorded time outside that shape refuses the call.
  * **A store that exists but cannot be read refuses.** Every open goes through
    `state_schema.open_control`, and the three tables are required at
    construction, so a store of another shape is refused rather than read as
    "no leases". A busy store refuses `lock_held` (retryable), never a raw
    `sqlite3` error.
  * **A fact a write depends on is read again inside the write's
    transaction.** Every writing method does its slow observation first (a
    process walk, a folder listing), then, under one `BEGIN IMMEDIATE`, re-reads
    the rows it decided on and either writes or refuses/retries; no writer can
    slip a conflicting row between the decision and the write. The methods and
    what they re-read are listed in the docstrings.
  * **A path rule.** `_path_key` is the one spelling of a folder, and a
    worktree lease is refused when its folder is the class root, outside it, or
    reached through a link.

Conventions this module fixes (P06 and S7a read them, `docs/steps/S2-P05.md`
records them):

  * a **worktree** lease records its folder as `tmp_dir`, normalised with
    `_path_key`; a second lease on the same folder, a parent of it or a child
    of it is refused `lease_held`;
  * a **remote-write** repo key is `owner/name`, lower case, without a URL, a
    trailing slash or `.git`; anything else is refused `lease_invalid`;
  * a **slot** records the id of the `session` lease it belongs to
    (`slot_leases.lease_id`): the held lease of kind `session` whose scope is
    the slot's session id, or the `lease_id` the caller names. `slot_link`
    exposes it, and `reclaim_slot` frees an ended slot whose session is gone.

Stdlib only, Python 3.10.
"""
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Sequence

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import paths  # noqa: E402
import state_schema as schema  # noqa: E402
import sweeper  # noqa: E402

INTERFACE = "LeaseStore"

# One time format: UTC, second resolution, explicit `Z`. `state_schema` writes
# local time for the ledger; the lease table has no cross-module reader and a
# lease must not move when the workstation's clock or zone does, so this store
# mints and requires UTC and refuses anything else (never read as "not
# expired").
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TIME_EXAMPLE = "2030-01-01T00:00:00Z"

# A ceiling on a lease's life: ten years. Beyond it, and for infinity, NaN or a
# bool, the call refuses rather than overflowing a date.
MAX_TTL_SECONDS = 10 * 365 * 86400

# Where a close moves a tree: inside the class root, so it is one rename.
TRASH_NAME = ".trash"
GIT_TIMEOUT = 120

# A lease past its end pages after this long: the frozen signature's default
# (60 s) and the STO-2/GOV-1 threshold the governor asks for (15 min).
DEFAULT_GRACE_SECONDS = 60
OVERDUE_GRACE_SECONDS = 900

# The largest clock difference a Windows domain tolerates -- Kerberos' five
# minutes -- in FILETIME units of 100 ns. A child born more than this before the
# creation time recorded for its parent cannot be that parent's child: a number
# a short-lived process used is reused by a long-lived orphan's parent row on a
# loaded machine, and the orphan must not hold the lease (r29; plan STO-2 R24).
# The limit: a clock set back by more than five minutes during a lease can make
# one of our own children look older than us, and it is then not held.
CLOCK_SKEW_100NS = 5 * 60 * 10 ** 7

# What the store needs from the file (the schema names it per requirement).
REQUIRED_TABLES = schema.REQUIRED_TABLES["sto-2"]

_MAX_PID = 0xFFFFFFFF
_NO_ROW = object()   # "no process row for this pid", distinct from a NULL time
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x00000102
_ERROR_INVALID_PARAMETER = 87
_TH32CS_SNAPPROCESS = 0x00000002


def wall_clock():
    """The wall clock in the one format this store writes (UTC, `Z`)."""
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


def _parse(value, call):
    """One recorded time; a value outside the format is refused, not guessed."""
    try:
        return datetime.strptime(str(value), TIME_FORMAT)
    except (TypeError, ValueError):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_INVALID,
            f"the recorded time {value!r} is not {TIME_EXAMPLE} (UTC, one "
            f"format); it is not read as 'not expired'") from None



# git: only in a view repository of our own; the lane's config is never read, so
# no include, filter, hook, fsmonitor or promisor in it can run.
GIT_CONFIG = ("[core]\nrepositoryformatversion=0\nbare=false\nfilemode=false\n"
              "symlinks=false\nignorecase=true\nlongpaths=true\n"
              "hooksPath=NUL\nfsmonitor=false\n")
IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
               "BISECT_START", "rebase-merge", "rebase-apply", "sequencer")  # any
KEEP_ENV = ("PATH", "SystemRoot", "SystemDrive", "COMSPEC", "TEMP", "TMP",
            "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
            "PATHEXT", "WINDIR", "OS", "PROCESSOR_ARCHITEW6432")
_GIT = []


def _git_exe():
    """git.exe by its absolute path, found once in PATH, never from a folder."""
    if not _GIT:
        found = None
        for folder in os.environ.get("PATH", "").split(os.pathsep):
            candidate = Path(folder) / "git.exe" if folder and os.path.isabs(folder) else None
            if candidate is not None and candidate.is_file():
                found = os.path.abspath(str(candidate))
                break
        _GIT.append(found)
    return _GIT[0]


def _present(path):
    """True when the path exists; any other error is a refusal, not absence."""
    try:
        os.stat(sweeper.extended_path(path))
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _Unlisted(f"{path} cannot be read: {type(exc).__name__}") from None
    return True


def _view(gitdir, base):
    """A temporary repository of our own: our config, their objects and refs."""
    view = Path(tempfile.mkdtemp(prefix="view-", dir=str(base)))

    def stat_of(path):
        try:
            return os.stat(str(path))
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _Unlisted(f"{path} cannot be read: {type(exc).__name__}") from None

    try:
        for part in ("objects/info", "refs", "info"):
            (view / part).mkdir(parents=True, exist_ok=True)
        plain = str(gitdir)
        if plain.startswith("\\\\?\\"):
            plain = plain[4:]
        (view / "objects" / "info" / "alternates").write_text(
            (Path(plain) / "objects").as_posix() + "\n", encoding="utf-8",
            newline="\n")
        (view / "config").write_text(GIT_CONFIG, encoding="utf-8", newline="\n")
        for name in ("HEAD", "packed-refs", "shallow", "info/exclude", "index"):
            source = Path(gitdir) / name
            info = stat_of(source)
            if info is None or not stat.S_ISREG(info.st_mode):
                continue
            target = view / ("index.real" if name == "index" else name)
            shutil.copyfile(str(source), str(target))
        info = stat_of(Path(gitdir) / "refs")
        if info is not None and stat.S_ISDIR(info.st_mode):
            shutil.copytree(str(Path(gitdir) / "refs"), str(view / "refs"),
                            dirs_exist_ok=True)
    except (OSError, ValueError) as exc:
        shutil.rmtree(str(view), ignore_errors=True)
        raise _Unlisted(f"{gitdir} cannot be read into a view: "
                        f"{type(exc).__name__}: {exc}") from None
    return view

def _clean_env():
    """The environment git runs in: no inherited GIT_*, no system/global config."""
    env = {name: os.environ[name] for name in KEEP_ENV if name in os.environ}
    env.update(dict(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                    GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1",
                    GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
                    GIT_ALLOW_PROTOCOL="never"))
    return env


def _view_env(view, folder):
    """A view's own environment: no inherited GIT_*, the view as the git dir."""
    env = _clean_env()
    env.update(dict(GIT_DIR=str(view), GIT_WORK_TREE=str(folder)))
    return env


def _g(exe, view, env, *args):
    """One git call in the view; its own folder is the current directory."""
    try:
        return subprocess.run([exe, *args], cwd=str(view), capture_output=True,
                              text=True, encoding="utf-8",
                              errors="surrogateescape", env=env,
                              timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None


def _ok(answer):
    """True when a git call ran, exited 0 and said nothing on stderr."""
    return (answer is not None and answer.returncode == 0
            and not (answer.stderr or "").strip())


def _why(answer, what):
    """A failed git call, with its exit code and the head of its stderr."""
    if answer is None:
        return f"{what}: git did not run (no answer, or it timed out)"
    text = " ".join((answer.stderr or "").split())[:200]
    if answer.returncode == 0:
        return f"{what}: git exited 0 but wrote to stderr: {text}"
    return f"{what}: git exited {answer.returncode}: {text or 'no stderr'}"



def _status(view, folder, env, exe):
    """(clean, ignored, why): a fresh index under false, then true, autocrlf."""
    ignored, dirty = {"count": 0, "named": []}, None
    for crlf in ("false", "true"):
        scratch = dict(env, GIT_INDEX_FILE=str(view / ("i-" + crlf)))
        answer = _g(exe, view, scratch, "-c", "core.autocrlf=" + crlf,
                    "read-tree", "HEAD")
        if not _ok(answer):
            return None, ignored, _why(answer, "HEAD cannot be read")
        answer = _g(exe, view, scratch, "-c", "core.autocrlf=" + crlf,
                    "status", "--porcelain", "-uall", "--ignored")
        if not _ok(answer):
            return None, ignored, _why(answer, "git did not answer")
        lines = [one for one in answer.stdout.splitlines() if one.strip()]
        here = [one[3:] for one in lines if one.startswith("!!")]
        ignored = {"count": len(here), "named": here[:20]}
        changed = [one for one in lines if not one.startswith("!!")]
        if not changed:
            return True, ignored, None
        dirty = dirty or changed
    return False, ignored, ("what is on disk is not what HEAD holds (a change, "
                            f"an assume-unchanged or skip-worktree edit, or an "
                            f"untracked file): {dirty[0][:60]}")

def _staged(view, env, exe):
    """None when nothing is staged, or the first staged path."""
    index = view / "index.real"
    if not index.exists():
        return None
    answer = _g(exe, view, dict(env, GIT_INDEX_FILE=str(index)),
                "diff-index", "--cached", "--name-only", "HEAD", "--")
    if not _ok(answer):
        return _why(answer, "its index cannot be read")
    names = [one for one in answer.stdout.splitlines() if one.strip()]
    return names[0] if names else None

def _lost_refs(view, gitdir, env, exe, inside):
    """None when nothing is lost by the move, or what would be."""
    if not inside:
        if _ok(_g(exe, view, env, "symbolic-ref", "--quiet", "HEAD")):
            return None
        held = _g(exe, view, env, "for-each-ref", "--contains", "HEAD",
                  "--format=%(refname)", "refs/heads")
        if not _ok(held):
            return _why(held, "git did not answer about refs/heads")
        if held.stdout.strip():
            return None
        return ("a detached HEAD on no branch, and its git data lives outside "
                "the folder, so its commit would be the one lost")
    answer = _g(exe, view, env, "rev-list", "-n", "1", "HEAD", "--all",
                "--not", "--remotes")
    if not _ok(answer):
        return _why(answer, "git did not answer whether its commits are pushed")
    if answer.stdout.strip():
        return ("a commit reachable from a branch, tag, stash or HEAD is on no "
                "remote-tracking branch")
    try:
        text = Path(sweeper.extended_path(
            Path(gitdir) / "logs" / "refs" / "stash")).read_text(
                encoding="utf-8", errors="replace")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        return f"its stash log cannot be read: {type(exc).__name__}"
    older = sorted({line.split()[1] for line in text.splitlines()
                    if len(line.split()) > 1})
    if older:
        answer = _g(exe, view, env, "rev-list", "-n", "1", *older,
                    "--not", "--remotes")
        if not _ok(answer):
            return _why(answer, "git did not answer about its stash entries")
        if answer.stdout.strip():
            return "a stash entry below the top is on no remote-tracking branch"
    refs = _g(exe, view, env, "for-each-ref",
              "--format=%(objecttype)|%(*objecttype)|%(refname)")
    if not _ok(refs):
        return _why(refs, "git did not answer about its refs")
    for line in refs.stdout.splitlines():
        kind, peeled, name = line.split("|", 2)
        if kind != "commit" and not (kind == "tag" and peeled == "commit"):
            return f"{name} points to a {peeled or kind}, not a commit"
    return None

def _shape_of(repo, leased):
    """(kind, gitdir) for a known shape, or (None, why); a linked worktree is not."""
    marker = Path(repo) / ".git"
    try:
        info = os.stat(sweeper.extended_path(marker))
    except FileNotFoundError:
        return None, f"{repo}: no .git, though it was found as a repository"
    except OSError as exc:
        return None, f"{repo}: its .git cannot be read: {type(exc).__name__}"
    if stat.S_ISDIR(info.st_mode):
        return "inside", marker
    try:
        text = Path(sweeper.extended_path(marker)).read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        return None, f"{repo}: its .git file cannot be read: {type(exc).__name__}"
    if not text.lower().startswith("gitdir:"):
        return None, f"{repo}: a .git file that does not name a git dir"
    target = text.split(":", 1)[1].strip()
    target = Path(os.path.abspath(target if os.path.isabs(target)
                                 else os.path.join(str(repo), target)))
    parts = [part.lower() for part in target.parts]
    if "worktrees" in parts:
        return None, f"{repo}: a linked worktree, not a known shape here"
    if "modules" in parts:
        return None, f"{repo}: a gitlink (submodule), not a known shape here"
    try:
        here = os.stat(sweeper.extended_path(target))
    except FileNotFoundError:
        return None, f"{repo}: its .git file names {target}, which is not there"
    except OSError as exc:
        return None, (f"{repo}: its .git file names {target}, which cannot be "
                      f"read: {type(exc).__name__}")
    if not stat.S_ISDIR(here.st_mode):
        return None, f"{repo}: its .git file names {target}, which is not a folder"
    leased_key = os.path.normcase(os.path.realpath(str(leased)))
    if os.path.normcase(os.path.realpath(str(target))).startswith(leased_key + os.sep):
        return None, f"{repo}: a .git file pointing inside the leased folder"
    return "outside", target

def _make_writable(tree):
    """Clear the read-only bit so the sweeper can remove; links are not walked."""
    stack = [str(tree)]
    while stack:
        current = stack.pop()
        extended = sweeper.extended_path(current)
        try:
            folder = stat.S_ISDIR(os.lstat(extended).st_mode)
        except OSError:
            continue
        try:
            os.chmod(extended, stat.S_IWRITE | stat.S_IREAD
                     | (stat.S_IEXEC if folder else 0))
        except OSError:
            pass
        if folder and not sweeper.is_reparse_point(current):
            try:
                with os.scandir(extended) as listed:
                    stack.extend(entry.path for entry in listed
                                 if not sweeper.is_reparse_point(entry.path))
            except OSError:
                pass


def _entries(folder):
    """Every entry under `folder` in the plain path form, with its own type."""
    found, stack = [], [Path(folder)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(sweeper.extended_path(current)) as listed:
                names = [entry.name for entry in listed]
        except OSError as exc:
            raise _Unlisted(f"{current} cannot be listed: {exc}") from None
        for name in names:
            path = current / name
            if sweeper.is_reparse_point(path):
                found.append((path, "link"))
                continue
            try:
                here = stat.S_ISDIR(os.lstat(sweeper.extended_path(path)).st_mode)
            except OSError:
                here = False
            found.append((path, "dir" if here else "file"))
            if here and name != ".git":
                stack.append(path)
    return found


def _file_id(path):
    """A folder's identity on its volume (device and file index), or None."""
    try:
        info = os.stat(sweeper.extended_path(path))
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


def _facts(value):
    """The facts a sidecar records: the ignored count and what was noted."""
    ignored = (value or {}).get("ignored") if isinstance(value, dict) else None
    noted = (value or {}).get("noted") if isinstance(value, dict) else None
    return ({"count": int(ignored["count"]),
             "named": [str(one) for one in ignored.get("named") or []][:20]}
            if isinstance(ignored, dict) and isinstance(ignored.get("count"), int)
            else {"count": 0, "named": []},
            [str(one) for one in noted or []][:20])


class _Unlisted(Exception):
    """A folder that cannot be listed is refused, never read as empty."""


def _plain_path(value):
    """The path without the extended-length prefix, a UNC prefix folded back."""
    text = str(value)
    if text.startswith("\\\\?\\"):
        text = text[4:]
        if text[:4].upper() == "UNC\\":
            text = "\\\\" + text[4:]
    return text


def _bare_shape(items):
    """True when one folder's own entries have the shape of a bare repository."""
    named = {item.name.lower(): item for item in items}
    head, objects, refs = named.get("head"), named.get("objects"), named.get("refs")
    try:
        return (head is not None and head.is_file(follow_symlinks=False)
                and objects is not None
                and objects.is_dir(follow_symlinks=False)
                and refs is not None and refs.is_dir(follow_symlinks=False))
    except OSError:
        return False


def _common_of(private):
    """The common git dir a linked worktree's private dir names."""
    try:
        text = (Path(sweeper.extended_path(Path(private) / "commondir"))
                .read_text(encoding="utf-8", errors="replace")).strip()
    except OSError as exc:
        raise _Unlisted(f"{private}: its commondir cannot be read: "
                        f"{type(exc).__name__}") from None
    if not text:
        raise _Unlisted(f"{private}: its commondir is empty")
    return Path(os.path.abspath(os.path.join(str(private), text)))


def _repo_ruling(repo, folder, base, exe, ignored, noted):
    """One repository root's checks: (kind, detail), and the facts it noted.

    `kind` is "uncommitted", "unpushed", "unreadable", or "" when a move would
    lose nothing. The words are the close's own: `_ruling` answers a close with
    them, and the class sweep asks this same function rather than writing a
    second git check (S4-O32 Q-4).
    """
    def loose(path):
        return os.path.lexists(sweeper.extended_path(path))

    try:
        shape, gitdir = _shape_of(repo, folder)
    except _Unlisted as exc:
        return "unreadable", str(exc)
    if shape is None:
        return "unreadable", f"shape not known: {gitdir}"
    disk = Path(sweeper.extended_path(gitdir))
    for name in IN_PROGRESS:
        if loose(disk / name):
            return "uncommitted", (f"{repo}: "
                                   f"{name.rstrip('_').replace('-', ' ')} in progress")
    try:
        if _present(disk / "reftable"):
            return "unreadable", f"shape not known: {repo} holds a reftable folder"
        if _present(Path(sweeper.extended_path(repo)) / ".gitmodules"):
            return "unreadable", f"shape not known: {repo} holds .gitmodules"
        view = _view(disk, base)
    except _Unlisted as exc:
        return "unreadable", str(exc)
    for name in ("modules", "worktrees"):
        try:
            content = os.listdir(sweeper.extended_path(disk / name))
        except OSError:
            content = []
        if content:
            return "unreadable", f"shape not known: {repo} holds {name}/ with content"
    env = _view_env(view, repo)
    links = _g(exe, view, env, "ls-tree", "-r", "HEAD")
    if not _ok(links):
        return "unreadable", f"{repo}: {_why(links, 'HEAD cannot be read')}"
    if any(line.startswith("160000") for line in links.stdout.splitlines()):
        return "unreadable", f"shape not known: {repo} has a gitlink (submodule)"
    clean, sampled, why = _status(view, repo, env, exe)
    ignored["count"] = ignored["count"] + sampled["count"]
    ignored["named"] = (ignored["named"] + sampled["named"])[:20]
    if clean is None or not clean:
        return "uncommitted", f"{repo}: {why}"
    staged = _staged(view, env, exe)
    if staged is not None:
        return "uncommitted", f"{repo}: staged work is not in HEAD: {staged[:60]}"
    loss = _lost_refs(view, disk, env, exe, shape == "inside")
    if loss is not None:
        return "unpushed", f"{repo}: {loss}"
    tags = _g(exe, view, env, "for-each-ref", "--format=%(objecttype) %(refname)",
              "refs/tags")
    if _ok(tags):
        for line in tags.stdout.splitlines():
            kind, _, name = line.partition(" ")
            if kind == "tag":
                noted.append(f"{name} is an annotated tag whose object no "
                             f"remote is known to hold")
    lfs = disk / "lfs" / "objects"
    try:
        here = os.stat(sweeper.extended_path(lfs))
    except FileNotFoundError:
        here = None
    except OSError as exc:
        return "unreadable", f"its lfs folder cannot be read: {type(exc).__name__}"
    if here is not None and stat.S_ISDIR(here.st_mode):
        held = 0
        for root, _, files in os.walk(sweeper.extended_path(lfs)):
            held += len(files)
            if held > 500:
                break
        if held:
            noted.append(f"{lfs} holds {held} file(s) that no remote is "
                         f"known to hold")
    return "", ""


def _folder_reason(repo, exe):
    """One ordinary repository root, by the close's own checks."""
    base = Path(tempfile.mkdtemp(prefix="sweep-view-"))
    ignored, noted = {"count": 0, "named": []}, []
    try:
        kind, detail = _repo_ruling(Path(repo), Path(repo), base, exe,
                                    ignored, noted)
    except _Unlisted as exc:
        return "unreadable", str(exc)
    finally:
        shutil.rmtree(str(base), ignore_errors=True)
    return kind, detail


def _linked_reason(repo, private, exe):
    """A linked worktree: its own HEAD and index over the common repository.

    `--all` is never asked here: the refs it would read are the repository's
    other worktrees' branches, and a sibling's unpushed commit is not this
    worktree's loss (S4-O32 Q-4).
    """
    private = Path(sweeper.extended_path(private))
    try:
        common = _common_of(private)
    except _Unlisted as exc:
        return "unreadable", str(exc)
    base = Path(tempfile.mkdtemp(prefix="sweep-view-"))
    try:
        for name in IN_PROGRESS:
            if os.path.lexists(sweeper.extended_path(private / name)):
                return "uncommitted", (f"{repo}: "
                                       f"{name.rstrip('_').replace('-', ' ')} in progress")
        try:
            if _present(common / "reftable"):
                return "unreadable", (f"shape not known: {repo} holds a reftable "
                                      f"folder")
            if _present(Path(sweeper.extended_path(repo)) / ".gitmodules"):
                return "unreadable", f"shape not known: {repo} holds .gitmodules"
            view = _view(common, base)
            shutil.copyfile(str(private / "HEAD"), str(view / "HEAD"))
            index = private / "index"
            if index.is_file():
                shutil.copyfile(str(index), str(view / "index.real"))
            else:
                (view / "index.real").unlink(missing_ok=True)
        except _Unlisted as exc:
            return "unreadable", str(exc)
        except OSError as exc:
            return "unreadable", (f"{repo}: its HEAD cannot be read: "
                                  f"{type(exc).__name__}")
        env = _view_env(view, repo)
        links = _g(exe, view, env, "ls-tree", "-r", "HEAD")
        if not _ok(links):
            return "unreadable", f"{repo}: {_why(links, 'HEAD cannot be read')}"
        if any(line.startswith("160000") for line in links.stdout.splitlines()):
            return "unreadable", f"shape not known: {repo} has a gitlink (submodule)"
        clean, _sampled, why = _status(view, repo, env, exe)
        if clean is None or not clean:
            return "uncommitted", f"{repo}: {why}"
        staged = _staged(view, env, exe)
        if staged is not None:
            return "uncommitted", f"{repo}: staged work is not in HEAD: {staged[:60]}"
        pushed = _g(exe, view, env, "rev-list", "-n", "1", "HEAD",
                    "--not", "--remotes")
        if not _ok(pushed):
            return "unreadable", (f"{repo}: "
                                  f"{_why(pushed, 'its own HEAD cannot be read')}")
        if pushed.stdout.strip():
            return "unpushed", (f"{repo}: the worktree's HEAD is on no "
                                f"remote-tracking branch")
        return "", ""
    finally:
        shutil.rmtree(str(base), ignore_errors=True)


def _bare_reason(repo, exe):
    """A bare repository: no work tree, so only its refs can be lost."""
    base = Path(tempfile.mkdtemp(prefix="sweep-view-"))
    try:
        try:
            if _present(Path(repo) / "reftable"):
                return "unreadable", (f"shape not known: {repo} holds a reftable "
                                      f"folder")
            view = _view(Path(repo), base)
        except _Unlisted as exc:
            return "unreadable", str(exc)
        env = _view_env(view, repo)
        pushed = _g(exe, view, env, "rev-list", "-n", "1", "--all",
                    "--not", "--remotes")
        if not _ok(pushed):
            return "unreadable", f"{repo}: {_why(pushed, 'its refs cannot be read')}"
        if pushed.stdout.strip():
            return "unpushed", f"{repo}: a ref is on no remote-tracking branch"
        return "", ""
    finally:
        shutil.rmtree(str(base), ignore_errors=True)


def sweep_reason(repo, exe=None):
    """Why one repository a class sweep found still holds work: (kind, detail).

    `kind` is "uncommitted", "unpushed", "unreadable", or "" when the folder
    holds nothing a move would lose. A sweep entry may hold several
    repositories; each is judged here by the close's own checks -- `_status`
    sees a skip-worktree or assume-unchanged edit, `_staged` staged work,
    `_lost_refs` a stash below the top -- over a view with a cleaned
    environment (no inherited `GIT_*`). A linked worktree is read by its own
    HEAD; a bare repository by its refs (S4-O32 Q-4).
    """
    exe = exe or _git_exe()
    if exe is None:
        return "unreadable", "git is not on PATH, so the folder cannot be read"
    repo = Path(_plain_path(repo))
    try:
        with os.scandir(sweeper.extended_path(repo)) as listed:
            own = list(listed)
    except OSError as exc:
        return "unreadable", f"{repo} cannot be listed: {type(exc).__name__}"
    marker = next((item for item in own if item.name.lower() == ".git"), None)
    if marker is None:
        if _bare_shape(own):
            return _bare_reason(repo, exe)
        return "unreadable", (f"{repo}: no .git, though it was found as a "
                              f"repository")
    try:
        if marker.is_dir(follow_symlinks=False):
            return _folder_reason(repo, exe)
        text = Path(sweeper.extended_path(marker.path)).read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        return "unreadable", (f"{repo}: its .git cannot be read: "
                              f"{type(exc).__name__}")
    if not text.lower().startswith("gitdir:"):
        return "unreadable", f"{repo}: a .git file that does not name a git dir"
    target = text.split(":", 1)[1].strip()
    target = Path(os.path.abspath(target if os.path.isabs(target)
                                 else os.path.join(str(repo), target)))
    parts = [part.lower() for part in target.parts]
    if "worktrees" in parts:
        return _linked_reason(repo, target, exe)
    if "modules" in parts:
        return "unreadable", (f"{repo}: a gitlink (submodule), not a shape the "
                              f"sweep removes")
    return _folder_reason(repo, exe)


def _ruling(folder, exe=None):
    """The refusal a close that is not a discard faces: (kind, detail, facts)."""
    exe = exe or _git_exe()
    if exe is None:
        return ("unknown", "git is not on PATH, so the folder cannot be read", {})
    try:
        entries = _entries(folder)
    except _Unlisted as exc:
        return ("unsaved", str(exc), {})
    repos = sorted({path.parent for path, kind in entries
                    if path.name.lower() == ".git" and kind in ("dir", "file")})
    ignored, noted = {"count": 0, "named": []}, []
    base = Path(tempfile.mkdtemp(prefix="close-view-"))

    def no(text):
        return ("unsaved", text, {"ignored": ignored, "noted": noted})

    try:
        for path, kind in entries:
            if kind == "link":
                return no(f"{path} is a link inside the folder; a close never "
                          f"moves through one")
            if kind == "dir" and path.name.lower() != ".git" \
                    and (path / "HEAD").is_file() \
                    and (path / "objects").is_dir() and (path / "refs").is_dir():
                return no(f"shape not known: {path} holds a bare repository")
            if kind == "file" and not any(
                    os.path.normcase(str(path)).startswith(
                        os.path.normcase(str(repo)) + os.sep) for repo in repos):
                return no(f"{path} belongs to no repository; a close without a "
                          f"discard does not move it")
        for repo in repos:
            kind, detail = _repo_ruling(repo, folder, base, exe, ignored, noted)
            if kind:
                return no(detail)
    finally:
        shutil.rmtree(str(base), ignore_errors=True)
    return (None, None, {"ignored": ignored, "noted": noted})

def _text(value, call, what, paths_ok=False):
    """A string argument; a Path is accepted only where a path is asked for."""
    if paths_ok and isinstance(value, os.PathLike):
        return os.fspath(value)
    if not isinstance(value, str):
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                   f"{what} must be a string, not "
                                   f"{type(value).__name__}")
    return value


def _long(path):
    """The long spelling of an existing path (8.3 expanded); links are not followed."""
    if os.name != "nt":
        return path
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    written = ctypes.windll.kernel32.GetLongPathNameW(
        ctypes.c_wchar_p(str(path)), buffer, len(buffer))
    return buffer.value if written else str(path)


def _longest_existing(path):
    """`path` with the longest existing prefix expanded out of its 8.3 names.

    A folder that does not exist yet still has a canonical key: its parent is
    expanded and the missing components are appended unchanged (B3a).
    """
    tail = []
    current = str(path)
    while True:
        try:
            if os.path.lexists(current):
                break
        except OSError:
            pass
        parent = os.path.dirname(current)
        if parent == current:
            break
        tail.append(os.path.basename(current))
        current = parent
    expanded = _long(current)
    for part in reversed(tail):
        expanded = os.path.join(expanded, part)
    return expanded


def _looks_like_path(text):
    """True for a value that is a path rather than a name (scope or tmp_dir)."""
    if not isinstance(text, str):
        return False
    text = text.strip()
    if not text:
        return False
    if text.startswith("\\?\\") or text.startswith("\\\\"):
        return True
    if text.startswith("\\") or text.startswith("/"):
        return True
    return len(text) > 2 and text[1:3] in (":\\", ":/")


def _casefold(text):
    """The one comparison rule: `lower()`, as Windows folds names.

    Not `casefold()`: the sharp s is a letter of its own on this file system, so
    `strasse` and `stra\u00dfe` are two folders (round 5, C2). Only the
    *comparison* key is folded; the stored spelling keeps the caller's case.
    """
    return os.path.normcase(text).lower()


def _path_key(value, call="acquire", paths_ok=True):
    """The one *spelling* two references to one folder share.

    The longest existing prefix is expanded out of its 8.3 names and the rest
    appended (B3a); case is folded with the Windows rule, Unicode included;
    `\\\\?\\`, `/`, `.`/`..` and the trailing dots and spaces Windows drops are
    folded — so `C:\\w\\a`, `c:/w/a/`, `\\\\?\\C:\\w\\a`, `C:\\w\\a.` and the 8.3
    `C:\\LONGFO~1\\a` are one key. A **link is not followed**: a folder reached
    through a junction is a different key, and `_first_link` refuses such a
    folder. A relative or empty path has no key.
    """
    text = _text(value, call, "a path", paths_ok=paths_ok).strip()
    if not text:
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_INVALID,
                                   "a worktree lease names a folder")
    if text.startswith("\\\\?\\"):
        text = text[4:]
        if text[:4].upper() == "UNC\\":
            text = "\\\\" + text[4:]
    text = text.replace("/", "\\")
    parts = text.split("\\")
    cleaned = []
    for index, part in enumerate(parts):
        if index == 0 and (part.endswith(":") or part == ""):
            cleaned.append(part)                      # a drive or UNC anchor
            continue
        stripped = part.rstrip(". ")
        cleaned.append(stripped if stripped else part)
    text = "\\".join(cleaned)
    if not os.path.isabs(text):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_INVALID,
            f"{value!r} is not an absolute path; a worktree is one")
    text = os.path.normpath(text)
    return _casefold(_longest_existing(text)).rstrip("\\")


def _display_path(value, call="acquire"):
    """The spelling the store keeps: the caller's case, resolved out of 8.3 and
    links, exactly as `_path_key` resolves it (round 5, C2).

    A verbatim name (`\\\\?\\...`) whose component ends with a dot or a space is
    refused: on the file system it names a different object from the folded
    spelling, and folding it would merge two folders.
    """
    raw = _text(value, call, "a path", paths_ok=True).strip()
    if raw.startswith("\\\\?\\"):
        body = raw[4:]
        if body[:4].upper() == "UNC\\":
            body = "\\\\" + body[4:]
        for part in body.replace("/", "\\").split("\\")[1:]:
            if part != part.rstrip(". "):
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_INVALID,
                    f"{value!r} is a verbatim name whose component "
                    f"{part!r} ends with a dot or a space; it names a different "
                    f"folder from the folded spelling and is refused")
    return _longest_existing(os.path.normpath(raw.replace("/", "\\")))


def _within_key(child, root):
    """True when `child` is `root` or under it, on folded keys."""
    return child == root or child.startswith(root + os.sep)


def _under(child_key, other_key):
    """True when the two keys name one folder or one contains the other."""
    return _within_key(child_key, other_key) or _within_key(other_key, child_key)


def _first_link(root, tree):
    """The first component under `root` that is a reparse point, or None.

    `os.path.islink` is False for a junction; every component between the class
    root and the tree is tested with `sweeper.is_reparse_point`, which sees it.
    The comparison is case-folded, because a stored key is, and each component
    is matched to its real name in its folder's listing.
    Returns "outside" when the tree is not under the root as spelled.
    """
    root_path = Path(_path_key(root, "read"))
    tree_path = Path(_path_key(tree, "read"))
    root_key = os.path.normcase(str(root_path))
    tree_key = os.path.normcase(str(tree_path))
    if not (tree_key == root_key or tree_key.startswith(root_key + os.sep)):
        return "outside"
    cursor = root_path
    for part in [one for one in tree_key[len(root_key):].split(os.sep) if one]:
        try:
            names = os.listdir(sweeper.extended_path(cursor))
        except OSError:
            return None                       # a component that does not exist
        match = next((name for name in names
                      if os.path.normcase(name) == part), part)
        cursor = cursor / match
        if sweeper.is_reparse_point(cursor):
            return str(cursor)
    return None


def _repo_scope(value, call):
    """`owner/name`, lower case, from the spellings a caller may hand in."""
    text = _text(value, call, "a repo").strip()
    text = re.sub(r"^[a-z][a-z0-9+.-]*://[^/]+/", "", text, flags=re.I)
    text = re.sub(r"^(?:[^@/]+@)?[^:/]+:", "", text)    # git@host:owner/name
    text = text.replace("\\", "/").strip("/")
    if text.lower().endswith(".git"):
        text = text[:-4]
    text = text.lower()
    parts = text.split("/")
    if len(parts) != 2 or not all(parts):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_INVALID,
            f"{value!r} is not owner/name; a repo key is that shape, lower case,"
            f" without a URL, a trailing slash or .git")
    return text


def lease_folders(kind, scope, tmp_dir, environ=None):
    """The folders one lease names, by its class and its scope (S4-O18 D-3).

    A recorded `tmp_dir` names its folder, and so does a scope that is a path.
    A **session** lease whose scope is a name (not a path) names the session's
    own folder under the sessions class root -- `sessions/<sid>` -- so a class
    sweep reads a held session lease as holding that folder. The class sweep
    and the store's locked move call this one function, so they cannot disagree
    about which folder a lease protects. A session scope with a dot component
    names no folder and is refused: `sessions/..\\wt\\escape` would otherwise
    protect an arbitrary sibling under `wt/` (S4-O32 Q-6).
    """
    found = []
    for value in (tmp_dir, scope):
        if isinstance(value, str) and value.strip() and _looks_like_path(value):
            found.append(value.strip())
    if kind == "session" and isinstance(scope, str) and scope.strip() \
            and not _looks_like_path(scope):
        root = paths.get("sessions", environ)
        text = scope.strip().replace("/", os.sep).replace("\\", os.sep)
        if text and not os.path.isabs(text):
            if any(part in (".", "..") for part in text.split(os.sep)):
                raise ifc.InterfaceRefused(
                    INTERFACE, "lease_folders", ifc.LEASE_INVALID,
                    f"a session scope with a dot component names no folder: "
                    f"{scope!r}")
            found.append(str(Path(root) / text))
    return found


#: The session states in which a session is over (STO-1 D3): nothing of it is
#: left to stop. `upkeep.ENDED` is this one list.
SESSION_ENDED = ("closed", "missing")


def session_keeps(entry, root, rows, held_ids):
    """Why the sessions row of this folder keeps it, or None (S4-O40 AE-5).

    The folder is `<sid>` under the sessions class root. The sessions table says
    whether that session is over: a state not in `SESSION_ENDED`, or the row's
    own lease still held. Folder and row meet by the sweep's one path key, so
    the case Windows ignores never decides, and the row's `lease_id` -- never a
    scope's spelling -- says which lease is the session's. One function: the
    plan asks it per entry, and the store's locked move asks it again inside the
    lock that renames, so a session started between the two keeps its folder.
    """
    key = sweeper.path_key(entry)
    for row in rows:
        sid = str(row.get("sid") or "")
        if not sid:
            continue
        if sweeper.path_key(Path(root) / sid) != key:
            continue
        state = str(row.get("state") or "")
        if state not in SESSION_ENDED:
            return "session %s is not ended (%s)" % (sid, state or "no state")
        lease_id = row.get("lease_id")
        if lease_id and str(lease_id) in held_ids:
            return "a lease of session %s is held (%s)" % (sid, lease_id)
        return None
    return None


# ---------------------------------------------------------------------------
# Processes: liveness by pid plus creation time, and the tree below them.
# ---------------------------------------------------------------------------

def _running(pid):
    """True, False, or None when the id may exist but cannot be observed.

    `OpenProcess(SYNCHRONIZE)` needs no read right, and `WaitForSingleObject(0)`
    answers whether the process is still running. A terminated process whose
    handle is still open reads as *not running* here, which is why the creation
    time is only consulted after this call. Only "invalid parameter" (no such
    process) is False; access denied, a failed wait and an unknown error are
    None, so an error never frees a lease. Never `os.kill(pid, 0)`: on Windows
    that terminates the process.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(_SYNCHRONIZE, False, int(pid))
    if not handle:
        return False if ctypes.get_last_error() == _ERROR_INVALID_PARAMETER \
            else None
    try:
        result = kernel32.WaitForSingleObject(handle, 0)
    finally:
        kernel32.CloseHandle(handle)
    if result == _WAIT_TIMEOUT:
        return True
    if result == 0:
        return False
    return None


def _process_table():
    """{pid: ppid} for every process by Toolhelp, or None when it cannot be read.

    None is not an empty table: a snapshot that failed must read as "unreadable"
    and hold a lease, never as "this process has no children".
    """
    if os.name != "nt":
        return {}
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = (("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260))

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD,
                                                  wintypes.DWORD)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = (wintypes.HANDLE,
                                         ctypes.POINTER(PROCESSENTRY32W))
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = (wintypes.HANDLE,
                                        ctypes.POINTER(PROCESSENTRY32W))
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    invalid = wintypes.HANDLE(-1).value
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == invalid:
        return None
    table = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return None
        while True:
            table[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return table


def _descendants(pids, created, depth_cap=32):
    """Living descendants of `pids`, minus the ones the number proves are not.

    `created` maps a recorded pid to its creation time. Windows keeps the
    parent id in the child after the parent exits, so this finds a grandchild
    that outlived its parent.

    One rule, and it is narrow (r26): a child is **not ours** only when it is
    proven to belong to the number's new holder -- the process at the parent's
    pid runs now, its creation time is known and is later than the recorded one,
    and the child's creation time is known and is not earlier than that holder's
    (`_proven_holder_child`). In every other case -- the holder is gone, a time
    cannot be read, the holder is older than the record (a clock that stepped
    back), the child is older than the holder or older than the recorded
    parent -- nothing is proven, and the lease is held (B1, round 5).

    The second way a child is **not ours** (r29) is the clock: born more than
    `CLOCK_SKEW_100NS` before the creation time recorded for its parent, it
    cannot be that parent's child -- a long-lived orphan whose parent's number a
    short-lived process once had (`_stranger_by_time`). It is not held and its
    subtree is not walked. Earlier by the slack or less, or with a time
    unreadable, it is in doubt and held. The named limit: a clock set back by
    more than five minutes during a lease makes one of our own children look
    older than us, and it is then not held.

    The walk stops at `depth_cap` levels. Anything still queued then was not
    examined, and not walked is not absent: it is reported in `unreadable`, so
    the lease is held (r28 (b)).

    The sentence this docstring carried until r26 ("a candidate whose creation
    time is not later than its parent's is not a descendant", should-fix 8) was
    too wide: it contradicts B1 -- a child older than the *holder* may be our own
    dead process's child, and holding is the safe side.

    A candidate that is **not running** is dead, not unreadable: a killed
    descendant whose handle is still open must not hold a lease for ever. One
    whose running state or creation time cannot be read is listed in
    `unreadable`, and a snapshot that cannot be taken returns None, which the
    caller treats as "unreadable" (should-fix 7).

    Returns (found, unreadable).
    """
    table = _process_table()
    if table is None:
        return None
    children = {}
    for pid, parent in table.items():
        children.setdefault(parent, []).append(pid)
    found = []
    unreadable = []
    seen = set(int(one) for one in pids)
    queue = [(int(one), created.get(int(one))) for one in pids]
    depth = 0
    while queue and depth < depth_cap:
        later = []
        for parent, parent_created in queue:
            # the process that holds the number *now*, when its time is readable
            holder = (ifc.process_creation_time(parent)
                      if parent_created is not None else None)
            for child in children.get(parent, ()):
                if child in seen:
                    continue
                seen.add(child)
                running = _running(child)
                child_created = ifc.process_creation_time(child)
                if running is None or (running is True and child_created is None):
                    unreadable.append(child)
                elif _stranger_by_time(parent_created, child_created):
                    # born more than the slack before its parent: not ours, and
                    # nothing below it is either, so its subtree is not walked
                    # (r29)
                    continue
                elif running is False:
                    pass                      # exited: not a hold, but walk on
                elif _proven_holder_child(parent_created, holder, child_created):
                    # proven the number's new holder's: not ours, and its
                    # own subtree is not walked -- below it nothing can be
                    # proven any more, and its grandchildren would hold the
                    # lease for ever (r27 (a))
                    continue
                else:
                    # in doubt the lease is held: a child that cannot be proven
                    # another process's may be our dead process's (B1, round 5);
                    # the lead's release_overdue is the way out
                    found.append(child)
                later.append((child, child_created))
        queue = later
        depth += 1
    if queue:
        # the cap was reached with these parents unexamined (r28 (b)): what was
        # not walked is unreadable, not absent, and a descendant below them
        # cannot be ruled out, so the lease is held
        unreadable.extend(parent for parent, _ in queue)
    return sorted(found), sorted(unreadable)


def _proven_holder_child(recorded, holder, child_created):
    """Is this child **proven** to belong to the number's new holder? (r26)

    Only then is it not ours: the process at the parent's pid runs now, its
    creation time is known and is **later** than the recorded one -- a holder
    older than the record is a clock that stepped back, and proves nothing
    (r28 (a)) -- and the child's creation time is known and is **later** than
    that holder's -- a time equal to the holder's is the holder's own and proves
    nothing (r27 (b): in doubt held). In every other case nothing is proven --
    the holder is gone, a time cannot be read, the holder is older than the
    record, the child is older than or as old as the holder, or older than the
    recorded parent -- and the caller holds the lease (B1).
    """
    if not _creation_shape(recorded) or not _creation_shape(holder) \
            or not _creation_shape(child_created):
        return False
    return int(holder) > int(recorded) and int(child_created) > int(holder)


def _stranger_by_time(recorded, child_created):
    """Is this child born too long before the parent recorded for it? (r29)

    More than `CLOCK_SKEW_100NS` earlier (five minutes, the largest clock
    difference a Windows domain tolerates) cannot be its parent's child: a
    number a short-lived process used is reused, and a long-lived orphan whose
    parent row names that number is a stranger. Earlier by the slack or less,
    or with either time unreadable, proves nothing: held (B1).
    """
    if not _creation_shape(recorded) or not _creation_shape(child_created):
        return False
    return int(child_created) + CLOCK_SKEW_100NS < int(recorded)


def _living_text(pids):
    """The living descendants, each with its creation time (r29).

    At most ten are named and then how many more stood there, so the next red
    on a loaded machine explains itself instead of hiding behind one number.
    """
    named = [f"pid {pid} (created {ifc.process_creation_time(int(pid))})"
             for pid in pids[:10]]
    text = "living descendants of a recorded process: " + ", ".join(named)
    if len(pids) > 10:
        text += f", and {len(pids) - 10} more"
    return text


def _creation_shape(value):
    """True for a Windows FILETIME rendered as decimal text."""
    return isinstance(value, str) and value.isdigit() and 0 < len(value) <= 20


class LeaseStore:
    """The `LeaseStore` implementation; one `control.db`, opened by the schema.

    `clock` is a zero-argument callable returning the one UTC format, so a test
    can age a lease without writing to the table; production passes nothing.
    `environ` is the table `paths` resolves against (a test points `wt` at a
    temporary class root); production passes nothing.
    """

    def __init__(self, path, create=False, clock=None, environ=None,
                 git_exe=None):
        self.path = Path(path)
        self._clock = clock or wall_clock
        self._environ = environ
        self._git_exe = git_exe
        self._conn = schema.open_control(self.path, create=create)
        try:
            schema.require_tables(self._conn, REQUIRED_TABLES)
        except Exception:
            self._conn.close()
            self._conn = None
            raise

    # -- lifecycle --------------------------------------------------------
    def close(self):
        """Close the connection; a closed store refuses every call."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require_open(self, call):
        if self._conn is None:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_INVALID,
                                       "the store is closed")

    @staticmethod
    def _operational(call, exc):
        """A busy store is a retryable refusal, never a raw sqlite3 error (B5)."""
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.LOCK_HELD,
                "the store is busy; the call changed nothing and can be "
                f"retried ({exc})")
        return None

    @contextmanager
    def _writing(self, call):
        """One short transaction: a lease and its processes land together.

        Never holds the write lock across file work (B5): every caller does its
        file work before or after this block.
        """
        self._require_open(call)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise (self._operational(call, exc) or exc) from None
        try:
            yield self._conn
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            try:
                self._conn.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise (self._operational(call, exc) or exc) from None

    # -- small helpers ----------------------------------------------------
    def _now(self):
        return str(self._clock())

    def _ends_at(self, now, ttl_seconds, call):
        try:
            moment = datetime.strptime(now, TIME_FORMAT) + timedelta(
                seconds=int(ttl_seconds))
        except (TypeError, ValueError, OverflowError):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"a lease of {ttl_seconds!r}s does not fit the clock "
                f"{now!r}") from None
        return moment.strftime(TIME_FORMAT)

    def _ttl(self, ttl_seconds, call):
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds,
                                                          (int, float)):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"ttl_seconds {ttl_seconds!r} is not a number of seconds")
        number = float(ttl_seconds)
        if number != number or number in (float("inf"), float("-inf")):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"ttl_seconds {ttl_seconds!r} is not a finite number")
        if number < 0:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a lease may not end before it starts")
        if number > MAX_TTL_SECONDS:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"ttl_seconds {ttl_seconds!r} is longer than "
                f"{MAX_TTL_SECONDS}s (ten years)")
        return int(number)

    def _pid(self, value, call):
        """A pid the store can describe; anything else is `lease_invalid`.

        `lease_invalid` rather than `argument_missing`: the argument is there,
        it just cannot name a process (the frozen `add_process` docstring says
        so, and the contract suite's pid -1 case accepts only `lease_invalid`
        or `lease_not_held`).
        """
        if isinstance(value, bool) or not isinstance(value, int):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"a process id is a whole number, not {type(value).__name__}")
        if not 1 <= value <= _MAX_PID:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"a process id is 1..{_MAX_PID}, not {value}")
        return value

    def _identity(self, process, call):
        if not isinstance(process, ifc.ProcessIdentity):
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a process is a ProcessIdentity")
        return self._pid(process.pid, call)

    @staticmethod
    def _conflict(call, exc):
        """The schema's refusal codes, mapped; anything else stays a bug."""
        text = str(exc)
        if "lease_held" in text or "UNIQUE constraint failed" in text:
            return ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_HELD,
                                        "the scope has a holder")
        if "lease_final" in text:
            return ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_NOT_HELD,
                                        "the lease is already ended")
        return None

    def _row(self, lease_id):
        self._require_open("read")
        return self._conn.execute("SELECT * FROM leases WHERE id=?",
                                  (lease_id,)).fetchone()

    def _lease(self, lease_id):
        row = self._row(lease_id)
        if row is None:
            raise ifc.InterfaceRefused(INTERFACE, "read", ifc.LEASE_NOT_HELD,
                                       f"{lease_id!r} is not a lease")
        processes = tuple(
            ifc.ProcessIdentity(one["pid"], one["created_at"])
            for one in self._conn.execute(
                "SELECT pid, created_at FROM lease_processes WHERE lease_id=? "
                "ORDER BY pid", (lease_id,)).fetchall())
        return ifc.Lease(row["id"], row["kind"], row["scope"], row["owner_id"],
                         processes, row["tmp_dir"], row["granted_at"],
                         row["ends_at"], row["state"], row["release_owner_id"],
                         row["release_reason"], row["note"])

    def _record_process(self, conn, lease_id, process, role, call,
                        observed=_NO_ROW):
        """Write one process row; the same process again is a no-op (B1).

        `observed` is what the caller saw for this pid inside its transaction
        (`_NO_ROW` when it saw none, `None` for a row without a creation time),
        so a row that changed under it is refused rather than silently merged.
        A row that is already the same identity is left alone; a different
        identity replaces a dead one and is refused for a live one.
        """
        pid = self._identity(process, call)
        if observed is _NO_ROW:
            current = conn.execute(
                "SELECT created_at FROM lease_processes "
                "WHERE lease_id=? AND pid=?", (lease_id, pid)).fetchone()
            if current is None:
                conn.execute(
                    "INSERT INTO lease_processes(lease_id, pid, created_at, "
                    "role) VALUES(?, ?, ?, ?)",
                    (lease_id, pid, process.created_at, role))
                return
            observed = current["created_at"]
        else:
            current = conn.execute(
                "SELECT created_at FROM lease_processes "
                "WHERE lease_id=? AND pid=?", (lease_id, pid)).fetchone()
            if current is None or current["created_at"] != observed:
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_NOT_HELD,
                    f"pid {pid} changed on the lease while it was checked")
        if observed == process.created_at:
            if role is not None:
                conn.execute(
                    "UPDATE lease_processes SET role=COALESCE(role, ?) "
                    "WHERE lease_id=? AND pid=?", (role, lease_id, pid))
            return
        known = ifc.ProcessIdentity(pid, observed)
        state = self._state_of(known)
        if state == "alive":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"pid {pid} is alive as {known.as_dict()}; a live process is "
                f"not re-identified")
        if observed in (None, "") and process.created_at is not None:
            # a row without a time is corrected only with the time the running
            # process really has (round 5, C3)
            if _running(pid) is True and \
                    ifc.process_creation_time(pid) != process.created_at:
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_INVALID,
                    f"pid {pid} runs as "
                    f"{ifc.ProcessIdentity(pid, ifc.process_creation_time(pid)).as_dict()}"
                    f", not {process.created_at!r}; a wrong time is not stored")
        cursor = conn.execute(
            "UPDATE lease_processes SET created_at=?, role=COALESCE(?, role) "
            "WHERE lease_id=? AND pid=? AND created_at IS ?",
            (process.created_at, role, lease_id, pid, observed))
        if cursor.rowcount != 1:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_NOT_HELD,
                f"pid {pid} changed on the lease while it was checked")

    @staticmethod
    def _one_recorded(conn, lease_id, pid):
        """The row for one pid: `_NO_ROW`, or its creation time (maybe None)."""
        row = conn.execute(
            "SELECT created_at FROM lease_processes WHERE lease_id=? AND pid=?",
            (lease_id, pid)).fetchone()
        return _NO_ROW if row is None else row["created_at"]

    @staticmethod
    def _state_of(process):
        """alive / dead / unreadable for one identity (4.3a item 6).

        The running question comes first: a pid that is gone is dead even when
        the creation time recorded for it cannot be read, so a stale row cannot
        hold a lease for ever (should-fix 3). A running pid whose recorded time
        is missing or malformed is unreadable, therefore held.
        """
        running = _running(int(process.pid))
        if running is None:
            return "unreadable"
        if not running:
            return "dead"
        if not process.readable or not _creation_shape(process.created_at):
            return "unreadable"
        current = ifc.process_creation_time(int(process.pid))
        if current is None:
            return "unreadable"
        return "alive" if current == process.created_at else "dead"

    def liveness(self, process):
        """alive / dead / unreadable for one identity, for P06 (should-fix 6).

        Read-only and public: `GOV-6` counts a slot by the liveness of the
        processes it recorded, and must not reach into a private helper.
        `lease_invalid` for an identity that cannot name a process.

        **It answers for this one identity and does not look at descendants**:
        a dead parent with a living child is `dead` here. `reclaim` and
        `reclaim_slot` walk the tree; this call does not.
        """
        self._require_open("liveness")
        self._identity(process, "liveness")
        return self._state_of(process)

    def _children_alive(self, processes):
        """The living descendants of `processes`, or why there are none.

        Returns ("alive", [pids]) / ("unreadable", pid) / ("none", None). Every
        living descendant is returned, so the refusal can name them all (r29).
        A snapshot that cannot be taken is unreadable, never "no children"
        (should-fix 7); a candidate older than its parent is not a descendant
        (should-fix 8).
        """
        pids = [int(one.pid) for one in processes]
        if not pids:
            return ("none", None)
        created = {int(one.pid): one.created_at for one in processes}
        walked = _descendants(pids, created)
        if walked is None:
            return ("unreadable", None)
        found, unreadable = walked
        if found:
            return ("alive", found)
        if unreadable:
            return ("unreadable", unreadable[0])
        return ("none", None)

    def _expired(self, row, now, call):
        return _parse(row["ends_at"], call) <= _parse(now, call)

    # -- scope keys -------------------------------------------------------
    @staticmethod
    def _repo_or_none(text):
        try:
            return _repo_scope(text, "read")
        except ifc.InterfaceRefused:
            return None

    def _scope_matches(self, row, wanted):
        """One rule for `held(scope)`: the same spelling the key uses."""
        stored = row["scope"]
        if isinstance(wanted, os.PathLike):
            wanted = os.fspath(wanted)
        if not isinstance(wanted, str):
            return False
        if stored.lower() == wanted.strip().lower():
            return True
        if row["kind"] == "remote_write":
            left, right = self._repo_or_none(stored), self._repo_or_none(wanted)
            return left is not None and left == right
        folder = self._folder_of(row)
        if folder is not None and _looks_like_path(wanted):
            try:
                return folder == _path_key(wanted, "read")
            except ifc.InterfaceRefused:
                return False
        return False

    # -- worktree folder keys --------------------------------------------
    @staticmethod
    def _folder_of(row):
        """The folder a lease names, wherever it names it, or None.

        `tmp_dir` when the lease recorded one, else a scope that is a path —
        for any kind, so a worktree folder given as a scope and the same folder
        given as `tmp_dir` meet in one check (B3b).
        """
        try:
            if row["tmp_dir"]:
                return _path_key(row["tmp_dir"], "read")
            if _looks_like_path(row["scope"]):
                return _path_key(row["scope"], "read")
        except ifc.InterfaceRefused:
            return None
        return None

    @staticmethod
    def _group_of(row):
        """The exclusive group the schema's index uses for a row."""
        if row["kind"] in ("suite", "ab"):
            return "run"
        return row["kind"]

    def _other_folders(self, key, scope=None, kind=None, owner=None,
                       exclude=None, conn=None):
        """Held or expired leases that overlap `key` or repeat its scope.

        Called with the writing transaction's connection, so the answer is the
        one the insert is decided on (N1). Two ways to clash:
        * the **folder**: `key` equals, contains or lies inside another lease's
          folder, whatever spelling either side used (B3b);
        * the **scope**: same group and the same text under the Windows case
          rule (Unicode folded), which the schema's index does not cover.
        """
        connection = conn if conn is not None else self._conn
        clashes = []
        for row in connection.execute(
                "SELECT * FROM leases WHERE state IN ('held', 'expired')"
        ).fetchall():
            if exclude is not None and row["id"] == exclude:
                continue
            other = self._folder_of(row)
            if key is not None and other is not None and _under(key, other):
                # two leases of one kind never overlap; two of different kinds
                # may share a folder only under one owner — a lane's suite run,
                # session or temp folder inside its own worktree (round 5, C1)
                if self._group_of(row) == self._group_of({"kind": kind}) \
                        or row["owner_id"] != owner:
                    clashes.append((row["id"], row["tmp_dir"] or row["scope"]))
                    continue
            if (scope is not None and kind is not None
                    and self._group_of(row) == self._group_of({"kind": kind})
                    and _casefold(row["scope"]) == _casefold(scope)):
                clashes.append((row["id"], row["scope"]))
        return clashes

    def _leftover(self, row):
        """The worktree folder still on disk for this lease, or None."""
        if row["kind"] != "worktree" or not row["tmp_dir"]:
            return None
        if os.path.lexists(sweeper.extended_path(row["tmp_dir"])):
            return row["tmp_dir"]
        return None

    def _refuse_leftover(self, row, call, conn=None):
        """A worktree whose folder is on disk is not released or reclaimed.

        With `conn` the check runs inside the writing transaction, so the tree
        cannot appear between the check and the write.
        """
        leftover = None
        if conn is not None:
            fresh = conn.execute("SELECT kind, tmp_dir FROM leases WHERE id=?",
                                 (row["id"],)).fetchone()
            leftover = self._leftover(fresh if fresh is not None else row)
        else:
            leftover = self._leftover(row)
        if leftover is None:
            return
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_NOT_HELD,
            f"leftover worktree at {leftover}: it is still on disk, so the "
            f"scope is not freed under it; the worktree is closed by S7a's "
            f"close, and the lead's release_overdue frees the lease and "
            f"records it")

    def _root(self, call):
        root = paths.get("wt", self._environ)
        try:
            sweeper.assert_sweepable(root, self._environ)
        except sweeper.SweepRefused as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"the worktree class root {root} is not a root a sweep may "
                f"touch: {exc.reason}") from None
        return Path(root)

    # -- leases -----------------------------------------------------------
    def _scope_of(self, kind, scope, tmp_dir, call):
        """The scope as the key stores it, for every kind (should-fix 10).

        A remote-write scope is `owner/name`; **every** kind whose scope is a
        path is stored as that path's key (a worktree with no `tmp_dir`, a
        suite run's own folder); anything else is the caller's text with its
        surrounding space removed. One function makes a path key wherever a
        path is given (B3b).
        """
        text = scope.strip() if isinstance(scope, str) else scope
        if kind == "remote_write":
            return _repo_scope(text, call)
        if _looks_like_path(text):
            return _path_key(text, call)
        return text

    def acquire(self, kind, scope, owner_id, processes=(),
                ttl_seconds=0, tmp_dir=None):
        """Take a lease.

        `lease_held` (a live or expired holder of the scope, or of the folder),
        `lease_invalid` (a kind outside the closed list, an empty scope, a repo
        key that is not owner/name, an unusable folder), `argument_missing`
        (no owner, a ttl that is not a finite number of seconds, a process that
        is not a ProcessIdentity, a non-string scope), `lock_held` (the store
        is busy: nothing changed, retry).

        The folder key, the class-root check and the link walk are read before
        the transaction; the **overlap check runs inside it** with the insert
        (N1), so no second writer can take an overlapping folder between the
        two. The folder and the scope are stored as their keys, so two
        spellings of one folder are one holder.
        """
        if not kind or kind not in schema.LEASE_KINDS:
            raise ifc.InterfaceRefused(INTERFACE, "acquire", ifc.LEASE_INVALID,
                                       f"{kind!r} is not one of "
                                       f"{list(schema.LEASE_KINDS)}")
        scope = _text(scope, "acquire", "a scope")
        if not scope.strip():
            raise ifc.InterfaceRefused(INTERFACE, "acquire", ifc.LEASE_INVALID,
                                       "a lease names its scope")
        if not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "acquire",
                                       ifc.ARGUMENT_MISSING)
        owner_id = _text(owner_id, "acquire", "an owner")
        if not owner_id.strip():
            raise ifc.InterfaceRefused(INTERFACE, "acquire",
                                       ifc.ARGUMENT_MISSING,
                                       "an owner id is not blank")
        ttl = self._ttl(ttl_seconds, "acquire")
        folder = None
        if tmp_dir is not None:
            folder = _path_key(tmp_dir, "acquire")
        scope_path = scope if _looks_like_path(scope) else None
        scope = self._scope_of(kind, scope, folder, "acquire")
        folder_key = folder
        if folder_key is None and scope_path is not None:
            folder_key = scope             # the scope itself is a folder key
        # a path given as a scope goes through the tmp_dir checks (round 5, B2):
        # a verbatim trailing-dot name and an alias are refused. The alias check
        # walks up to the nearest **existing** parent, so a folder that does not
        # exist yet below a junction or a substituted drive is caught too
        # (round 6, item 1)
        for given in (tmp_dir, scope_path):
            if given is None:
                continue
            resolved = str(_display_path(given, "acquire")).rstrip(". ")
            if TRASH_NAME in [part.lower() for part in
                              Path(resolved).parts]:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_INVALID,
                    f"{given!r} is in the trash folder, which is not leased")
            probe = resolved
            while not os.path.lexists(probe):
                parent = os.path.dirname(probe)
                if parent == probe:
                    break
                probe = parent
            try:
                real = os.path.normcase(os.path.realpath(probe))
            except OSError as exc:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_INVALID,
                    f"the parent of {given!r} cannot be checked: "
                    f"{type(exc).__name__}: {exc}") from None
            if real != os.path.normcase(probe):
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_INVALID,
                    f"{given!r} is an alias of another folder (a link or a "
                    f"substituted drive at {probe}); a path reached through one "
                    f"is not leased")
        if kind == "worktree" and folder is not None:
            root = self._root("acquire")
            root_key = _path_key(root, "acquire")
            if not _within_key(folder, root_key) or folder == root_key:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_INVALID,
                    f"{tmp_dir!r} is not a tree inside the worktree class "
                    f"root {root}")
            link = _first_link(root, tmp_dir)
            if link is not None:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_INVALID,
                    f"{folder if link == 'outside' else link} is a link "
                    f"between the worktree root and the folder; a folder "
                    f"reached through a link is not leased")
        now = self._now()
        lease_id = "lease-" + uuid.uuid4().hex
        seen = set()
        with self._writing("acquire") as conn:
            # the same two facts again, inside the transaction: a parent that
            # became a link, and a folder or scope another writer took (N1, B3,
            # should-fix 4)
            clashes = self._other_folders(folder_key, scope=scope, kind=kind,
                                          owner=owner_id, conn=conn)
            if clashes:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_HELD,
                    f"another lease holds it: {clashes[0][1]} "
                    f"({clashes[0][0]})")
            if folder is not None and kind == "worktree":
                link = _first_link(root, tmp_dir)
                if link is not None:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "acquire", ifc.LEASE_INVALID,
                        f"{folder if link == 'outside' else link} is a link at "
                        f"the moment of the write; nothing was taken")
            try:
                conn.execute(
                    "INSERT INTO leases(id, kind, scope, owner_id, tmp_dir, "
                    "granted_at, ends_at, state) VALUES(?, ?, ?, ?, ?, ?, ?, "
                    "'held')",
                    (lease_id, kind, scope, owner_id,
                     _display_path(tmp_dir, "acquire") if tmp_dir is not None
                     else None, now, self._ends_at(now, ttl, "acquire")))
            except sqlite3.IntegrityError as exc:
                raise (self._conflict("acquire", exc) or exc) from None
            for process in processes or ():
                pid = self._identity(process, "acquire")
                if (pid, process.created_at) in seen:
                    continue                  # the same process again: a no-op
                seen.add((pid, process.created_at))
                self._record_process(conn, lease_id, process, None, "acquire")
        return self._lease(lease_id)

    def add_process(self, lease_id, process, role=None):
        """Record one more process under a held lease.

        `lease_not_held` (no such held lease), `argument_missing`, `lease_invalid`
        (the pid is already on the lease as a *different* identity and that
        process is alive), `lock_held`.

        The liveness of the identity already on the lease is decided before the
        transaction; inside it the lease row and that process row are read again
        and compared, and a change is refused rather than overwritten.
        """
        if not lease_id:
            raise ifc.InterfaceRefused(INTERFACE, "add_process",
                                       ifc.ARGUMENT_MISSING)
        self._require_open("add_process")
        pid = self._identity(process, "add_process")
        observed = self._one_recorded(self._conn, lease_id, pid)
        live = False
        if observed is not _NO_ROW and observed != process.created_at:
            live = self._state_of(ifc.ProcessIdentity(pid, observed)) == "alive"
        with self._writing("add_process") as conn:
            row = conn.execute("SELECT state FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(INTERFACE, "add_process",
                                           ifc.LEASE_NOT_HELD)
            now_there = self._one_recorded(conn, lease_id, pid)
            if now_there is _NO_ROW and observed is not _NO_ROW \
                    or now_there is not _NO_ROW and (
                        observed is _NO_ROW or now_there != observed):
                raise ifc.InterfaceRefused(
                    INTERFACE, "add_process", ifc.LEASE_NOT_HELD,
                    f"pid {pid} changed on the lease while it was checked")
            if live:
                raise ifc.InterfaceRefused(
                    INTERFACE, "add_process", ifc.LEASE_INVALID,
                    f"pid {pid} is alive as "
                    f"{ifc.ProcessIdentity(pid, observed).as_dict()}; a live "
                    f"process is not re-identified")
            self._record_process(conn, lease_id, process, role, "add_process",
                                 observed=observed)
        return self._lease(lease_id)

    def _own_held(self, lease_id, owner_id, call):
        """One held lease of this owner, or `lease_not_held`."""
        row = self._row(lease_id)
        if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_NOT_HELD,
                                       "not a held lease of this owner")
        return row

    def _recorded(self, conn, lease_id):
        """[(pid, created_at)] as the transaction sees them."""
        return [(one["pid"], one["created_at"]) for one in conn.execute(
            "SELECT pid, created_at FROM lease_processes WHERE lease_id=? "
            "ORDER BY pid", (lease_id,)).fetchall()]

    def release(self, lease_id, owner_id, reason=None):
        """Release a held lease by its owner.

        `lease_not_held` (not a held lease of this owner, or a worktree whose
        folder is still on disk), `argument_missing`, `lock_held`. The folder is
        read again inside the transaction, and the update is one conditional
        statement, so a race with another close ends as `lease_not_held`.
        """
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "release",
                                       ifc.ARGUMENT_MISSING)
        self._own_held(lease_id, owner_id, "release")
        now = self._now()
        with self._writing("release") as conn:
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
                raise ifc.InterfaceRefused(
                    INTERFACE, "release", ifc.LEASE_NOT_HELD,
                    "the lease ended while it was checked")
            self._refuse_leftover(row, "release", conn=conn)
            cursor = conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=? "
                "WHERE id=? AND state='held' AND owner_id=?",
                (now, owner_id, reason, lease_id, owner_id))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "release", ifc.LEASE_NOT_HELD,
                    "the lease ended while it was checked")
        return self._lease(lease_id)

    def release_overdue(self, lease_id, lead_id, reason, process_list):
        """The lead's release of a lease past its end, always possible.

        The recorded rows stay exactly as they are, and the lead's list goes
        into the note as evidence (round 5, C4); a worktree folder that is
        still on disk is *recorded* in the note too, and is not deleted (B4).
        Nothing the lead passes can stop a stuck lease from being released: a
        list that names an alive pid, a wrong identity or junk is recorded, not
        refused (should-fix 11).
        `lease_not_held` (no such held lease), `lease_not_expired`,
        `argument_missing`, `lock_held`.
        """
        if not lease_id or not lead_id or not reason:
            raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held":
            raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                       ifc.LEASE_NOT_HELD)
        now = self._now()
        if not self._expired(row, now, "release_overdue"):
            raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                       ifc.LEASE_NOT_EXPIRED,
                                       f"the lease ends at {row['ends_at']}")
        usable, unusable, seen = [], [], set()
        for entry in process_list or ():
            if isinstance(entry, ifc.ProcessIdentity):
                try:
                    self._identity(entry, "release_overdue")
                except ifc.InterfaceRefused:
                    unusable.append(repr(entry))
                else:
                    key = (entry.pid, entry.created_at)
                    if key not in seen:
                        seen.add(key)
                        usable.append(entry)
            else:
                unusable.append(repr(entry))
        leftover = self._leftover(row)
        notes = []
        if leftover:
            notes.append(f"leftover at release: {leftover}")
        if unusable:
            notes.append("unreadable at release: " + ", ".join(unusable[:5]))
        with self._writing("release_overdue") as conn:
            fresh = conn.execute("SELECT * FROM leases WHERE id=?",
                                 (lease_id,)).fetchone()
            if fresh is None or fresh["state"] != "held" \
                    or fresh["ends_at"] != row["ends_at"]:
                raise ifc.InterfaceRefused(
                    INTERFACE, "release_overdue", ifc.LEASE_NOT_HELD,
                    "the lease changed while it was checked")
            if self._leftover(fresh) is not None:
                notes.append(f"leftover at release: {fresh['tmp_dir']}")
            listed = "; ".join(entry.as_dict().__repr__() for entry in usable)
            if listed:
                notes.append(f"lead's list: {listed}")
            note = None
            if notes:
                try:
                    merged = json.loads(fresh["note"]) if fresh["note"] else {}
                except (TypeError, ValueError):
                    merged = {}
                merged["overdue"] = {"at": now, "text": "; ".join(notes)}
                note = json.dumps(merged, sort_keys=True)
            cursor = conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=?, note=COALESCE(?, note) "
                "WHERE id=? AND state='held'",
                (now, lead_id, reason, note, lease_id))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "release_overdue", ifc.LEASE_NOT_HELD,
                    "the lease ended while it was checked")
        return self._lease(lease_id)

    def held(self, scope=None):
        """Held leases, never None; `[]` is a legitimate answer.

        `scope` matches by the same spelling the licence key uses: a repo is
        compared as owner/name in either case, a worktree folder as a real
        normalised path, anything else by folded text.
        """
        self._require_open("held")
        rows = self._conn.execute(
            "SELECT * FROM leases WHERE state='held' "
            "ORDER BY granted_at, id").fetchall()
        return [self._lease(row["id"]) for row in rows
                if scope is None or self._scope_matches(row, scope)]

    def reclaim(self, lease_id, live, dead_owner=False):
        """Reclaim a lease whose processes are gone.

        `lease_not_held` (no such held lease, or a worktree folder still on
        disk), `lease_not_expired` (the lease has not ended — unless
        `dead_owner` is set, when the recorded processes' death is the evidence
        and its own end time is not asked), `lease_child_alive` (a recorded
        process, a supplied one, or a living descendant of either),
        `lease_child_unreadable` (an identity without a usable creation time, an
        unobservable process, a snapshot that cannot be taken), a held lease
        with no process row under `dead_owner=True` (unreadable, not dead),
        `argument_missing`, `lock_held`.

        `dead_owner=True` is the remote-write path's rule (LED-4 R24): a process
        killed inside a write leaves a lease with a minute left, and a restart's
        one lookup must not wait that minute. The death is *shown*, never
        assumed: every recorded process and its descendants must read dead, and
        an unreadable one refuses exactly as it does for an expired lease.

        The slow part — the process rows read and then classified, the
        descendant walk, the folder — happens first. Inside one
        `BEGIN IMMEDIATE` the lease row, its end time, the process rows and the
        folder are **read again and compared with what was observed**; a
        difference starts the observation again (three attempts), so a child
        added while the walk ran cannot be reclaimed past (N2).
        """
        if not lease_id:
            raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                       ifc.ARGUMENT_MISSING)
        supplied = [self._checked(one, "reclaim") for one in (live or ())]
        for _attempt in range(3):
            row = self._row(lease_id)
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                           ifc.LEASE_NOT_HELD)
            now = self._now()
            if not dead_owner and not self._expired(row, now, "reclaim"):
                raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                           ifc.LEASE_NOT_EXPIRED,
                                           f"the lease ends at {row['ends_at']}")
            observed = self._recorded(self._conn, lease_id)
            if dead_owner and not observed:
                raise ifc.InterfaceRefused(
                    INTERFACE, "reclaim", ifc.LEASE_CHILD_UNREADABLE,
                    f"{lease_id} records no process, so its death cannot be "
                    f"shown")
            recorded = [ifc.ProcessIdentity(pid, created)
                        for pid, created in observed]
            self._refuse_living(recorded, supplied, "reclaim")
            fresh = True
            with self._writing("reclaim") as conn:
                again = conn.execute("SELECT * FROM leases WHERE id=?",
                                     (lease_id,)).fetchone()
                if again is None or again["state"] != "held" \
                        or again["ends_at"] != row["ends_at"] \
                        or self._recorded(conn, lease_id) != observed:
                    fresh = False                      # someone wrote; re-observe
                else:
                    self._refuse_leftover(again, "reclaim", conn=conn)
                    cursor = conn.execute(
                        "UPDATE leases SET state='reclaimed' "
                        "WHERE id=? AND state='held'", (lease_id,))
                    if cursor.rowcount != 1:
                        fresh = False
                    else:
                        return self._lease(lease_id)
            if not fresh:
                continue
        raise ifc.InterfaceRefused(
            INTERFACE, "reclaim", ifc.LEASE_NOT_HELD,
            "the lease kept changing while it was checked; nothing was written")

    def _checked(self, process, call):
        """One supplied identity, or `argument_missing`."""
        self._identity(process, call)
        return process

    def _refuse_living(self, recorded, supplied, call):
        seen = set()
        for process in list(recorded) + list(supplied or ()):
            self._identity(process, call)
            key = (int(process.pid), process.created_at)
            if key in seen:
                continue
            seen.add(key)
            state = self._state_of(process)
            if state == "alive":
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_CHILD_ALIVE,
                    f"pid {process.pid} is alive")
            if state == "unreadable":
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_CHILD_UNREADABLE,
                    f"pid {process.pid}: its creation time cannot be read, so "
                    f"a dead process cannot be told from it")
        everything = list(recorded) + list(supplied or ())
        state, answer = self._children_alive(everything)
        if state == "unreadable":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_CHILD_UNREADABLE,
                ("the process snapshot cannot be read"
                 if not answer else
                 f"pid {answer}: its state was not read, or the walk stopped "
                 f"there")
                + "; a descendant cannot be ruled out")
        if state == "alive":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_CHILD_ALIVE,
                _living_text(answer))

    def acquire_remote_write(self, repo, owner_id, processes, ttl_seconds):
        """The one remote-write holder for a repo; the key is `owner/name`.

        `lease_held`, `lease_invalid` (a repo that is not owner/name),
        `argument_missing`, `lock_held`.
        """
        if not repo:
            raise ifc.InterfaceRefused(INTERFACE, "acquire_remote_write",
                                       ifc.LEASE_INVALID,
                                       "a remote-write lease names its repo")
        key = _repo_scope(repo, "acquire_remote_write")
        return self.acquire("remote_write", key, owner_id, processes,
                            ttl_seconds, None)

    # -- worktrees --------------------------------------------------------
    def _trash_entries(self, root, lease_id):
        folder = Path(root) / TRASH_NAME
        try:
            names = os.listdir(sweeper.extended_path(folder))
        except OSError:
            return []
        return sorted(folder / name for name in names
                      if name.startswith(lease_id + "-")
                      and not name.lower().endswith(".json"))

    @staticmethod
    def _sidecar(entry):
        """The sidecar of a trash entry: `<entry>.json`, next to it (A)."""
        entry = Path(entry)
        return entry.parent / (entry.name + ".json")

    def _sidecar_put(self, entry, data):
        """Write one sidecar; a folder or file that refuses is a refusal."""
        try:
            self._sidecar(entry).write_text(json.dumps(data, sort_keys=True),
                                            encoding="utf-8")
        except OSError as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                f"the sidecar for {Path(entry).name} cannot be written "
                f"({type(exc).__name__}: {exc}); nothing was changed") from None

    @staticmethod
    def _sidecar_read(entry):
        """The sidecar as a dict, or None when it is missing or unreadable."""
        path = Path(entry)
        if not path.name.lower().endswith(".json"):
            path = LeaseStore._sidecar(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def _worktree_checks(self, row, key, root, root_key, call):
        """The path facts a close depends on, and the leases around the folder."""
        def no(why):
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_INVALID, why)

        if key == root_key:
            no(f"{row['tmp_dir']} is the worktree class root itself, not a tree in it")
        if not _within_key(key, root_key):
            no(f"{row['tmp_dir']} is not inside the worktree class root {root}")
        found = paths.root_of(Path(key), environ=self._environ)
        if found is None or found[0] != "wt":
            no(f"{row['tmp_dir']} resolves outside the worktree class root")
        link = _first_link(root, row["tmp_dir"])
        if link is not None:
            no(f"{link if link != 'outside' else row['tmp_dir']} is a link between "
               f"the worktree root and the tree; a close never moves through one")
        self._refuse_other_lease(key, row, call)

    def _refuse_other_lease(self, key, row, call, conn=None):
        """No other held lease on or inside the folder (A)."""
        source = conn if conn is not None else self._conn
        for other in source.execute(
                "SELECT * FROM leases WHERE state='held' AND id<>?",
                (row["id"],)).fetchall():
            folder = self._folder_of(other)
            if folder is not None and _under(key, folder):
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_HELD,
                    f"{row['tmp_dir']} holds another held lease: "
                    f"{other['tmp_dir'] or other['scope']} ({other['id']})")

    def close_worktree(self, lease_id, owner_id, reason=None,
                       discard_unsaved=False):
        """Check, move the folder into `.trash` and release, in one transaction.

        `lease_held`, `lease_not_held`, `lease_child_alive` / `lease_child_unreadable`,
        `lease_unsaved` (the `_ruling`), `lease_invalid` (the class root or outside
        it, a link to or inside the tree, a folder that is not the one checked, a
        `.trash` that is not a real folder), `argument_missing` (a discard without
        a reason), `lock_held`. A close never deletes: the sidecar `<entry>.json`
        is written before the rename, and the checks, the rename and the release
        share one short `BEGIN IMMEDIATE` that re-reads the lease, its processes,
        the leases around the folder, the links to it and its file id. A failed
        commit renames back and drops the sidecar; a kill is finished by the
        repeated close, which takes the ignored facts and the reason from it.
        `sweep_trash` is the only deletion.
        """
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                       ifc.ARGUMENT_MISSING)
        if discard_unsaved and not (isinstance(reason, str) and reason.strip()):
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.ARGUMENT_MISSING,
                "discarding unsaved work needs an explicit reason, which is recorded")
        row = self._row(lease_id)
        if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                       ifc.LEASE_NOT_HELD,
                                       "not a held lease of this owner")
        if row["kind"] != "worktree" or not row["tmp_dir"]:
            return self._finish_close(lease_id, owner_id, reason)
        root = self._root("close_worktree")
        source = Path(row["tmp_dir"])
        facts = {}
        if os.path.lexists(sweeper.extended_path(source)):
            ident = _file_id(source)
            self._worktree_checks(row, _path_key(row["tmp_dir"], "close_worktree"),
                                  root, _path_key(root, "close_worktree"),
                                  "close_worktree")
            self._refuse_living([ifc.ProcessIdentity(pid, created) for pid,
                                 created in self._recorded(self._conn, lease_id)],
                                (), "close_worktree")
            if not discard_unsaved:
                kind, detail, facts = _ruling(source, self._git_exe)
                if kind is not None:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "close_worktree", ifc.LEASE_UNSAVED,
                        f"{detail}. The lead may discard it with an explicit reason")
            said = f"discarded unsaved work: {reason}" if discard_unsaved else reason
            self._move_aside(lease_id, owner_id, row, root, source, facts, said,
                             ident, discard_unsaved, reason)
            return self._lease(lease_id)
        entries = self._trash_entries(root, lease_id)
        entry = entries[0] if entries else None
        if entry is not None and discard_unsaved:
            side = self._sidecar_read(entry) or {}
            side.update({"discarded": True, "reason": reason})
            self._sidecar_put(entry, side)
        return self._finish_close(lease_id, owner_id, reason, facts,
                                  discarded=bool(discard_unsaved), entry=entry)

    def _move_aside(self, lease_id, owner_id, row, root, source, facts, said,
                    ident, discarded=False, reason=None):
        """The sidecar, the rename and the release in one short transaction (A)."""
        trash = Path(root) / TRASH_NAME
        try:
            if not os.path.lexists(sweeper.extended_path(trash)):
                os.makedirs(sweeper.extended_path(trash))
            elif sweeper.is_reparse_point(trash) or not trash.is_dir():
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                    f"{trash} is not a real folder; nothing was moved")
        except OSError as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                f"no trash folder under {root}: {exc}; nothing was moved") from None
        target = trash / ("%s-%s" % (lease_id, uuid.uuid4().hex))
        counts, noted = _facts(facts)
        self._sidecar_put(target, {"lease": lease_id, "path": str(source),
                                   "at": self._now(),
                                   "discarded": bool(discarded),
                                   "reason": reason, "ignored": counts,
                                   "noted": noted})
        moved = False
        try:
            with self._writing("close_worktree") as conn:
                again = conn.execute("SELECT * FROM leases WHERE id=?",
                                     (lease_id,)).fetchone()
                if again is None or again["state"] != "held" \
                        or again["owner_id"] != owner_id \
                        or again["tmp_dir"] != row["tmp_dir"]:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                        "the lease changed while the folder was checked; nothing moved")
                self._refuse_other_lease(_path_key(again["tmp_dir"]), again,
                                         "close_worktree", conn=conn)
                self._refuse_living([ifc.ProcessIdentity(pid, created) for pid,
                                     created in self._recorded(conn, lease_id)],
                                    (), "close_worktree")
                link = _first_link(root, row["tmp_dir"])
                if link is not None or ident is None or _file_id(source) != ident:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                        "the folder is not the one that was checked; nothing moved")
                moved = True
                try:
                    os.rename(sweeper.extended_path(source),
                              sweeper.extended_path(target))
                except OSError as exc:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                        f"{source} could not be moved aside ({type(exc).__name__}: "
                        f"{exc}); it is held open or on another volume, and "
                        f"nothing was changed") from None
                cursor = conn.execute(
                    "UPDATE leases SET state='released', released_at=?, "
                    "release_owner_id=?, release_reason=? "
                    "WHERE id=? AND state='held'",
                    (self._now(), owner_id, said or "worktree moved to the trash",
                     lease_id))
                if cursor.rowcount != 1:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                        "the lease ended while the folder was moved")
        except BaseException:
            if moved and os.path.lexists(sweeper.extended_path(target)) \
                    and not os.path.lexists(sweeper.extended_path(source)):
                try:
                    os.rename(sweeper.extended_path(target),
                              sweeper.extended_path(source))
                except OSError:
                    pass
            if not os.path.lexists(sweeper.extended_path(target)):
                try:
                    os.remove(sweeper.extended_path(self._sidecar(target)))
                except OSError:
                    pass
            raise

    def _finish_close(self, lease_id, owner_id, reason=None, facts=None,
                      discarded=False, entry=None):
        """Release a lease whose folder is already gone, or that is not a tree."""
        side = self._sidecar_read(entry) if entry is not None else None
        if side is not None:
            facts = {"ignored": side.get("ignored") or {},
                     "noted": side.get("noted") or []}
            if not discarded and side.get("discarded") and side.get("reason"):
                reason = f"discarded unsaved work: {side['reason']}"
        if discarded and reason:
            reason = f"discarded unsaved work: {reason}"
        with self._writing("close_worktree") as conn:
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held" \
                    or row["owner_id"] != owner_id:
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                    "the lease ended before this close could finish")
            conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=? WHERE id=? AND state='held'",
                (self._now(), owner_id, reason if reason is not None
                 else "worktree moved to the trash", lease_id))
        return self._lease(lease_id)

    def move_unleased(self, entry, target, move=None):
        """Move one class-sweep entry into `.trash` under the write lock.

        `lease_held` when a held lease names the entry, contains it, or lies
        inside it; `lease_invalid` when the entry is a link or a junction, or
        is not the entry that was checked; `lock_held` when the store is busy.
        The lease read, the second link and identity check and the rename share
        one short `BEGIN IMMEDIATE`, as `close_worktree` does, so no lease can
        be taken between the check and the move (S4-O18 D-5). A failed commit
        renames the entry back; `move` is the rename itself (the class sweep
        passes its own seam, so its kill test still stops between two moves).
        """
        if not entry or not target:
            raise ifc.InterfaceRefused(INTERFACE, "move_unleased",
                                       ifc.ARGUMENT_MISSING)
        source, destination = Path(entry), Path(target)
        key = _path_key(source, "move_unleased")
        if sweeper.is_reparse_point(source):
            raise ifc.InterfaceRefused(
                INTERFACE, "move_unleased", ifc.LEASE_INVALID,
                f"{source} is a link or a junction; a sweep never moves one")
        ident = _file_id(source)
        if ident is None:
            raise ifc.InterfaceRefused(
                INTERFACE, "move_unleased", ifc.LEASE_INVALID,
                f"{source} cannot be read; nothing was moved")
        moved = False
        try:
            with self._writing("move_unleased") as conn:
                held_ids = set()
                for row in conn.execute(
                        "SELECT * FROM leases WHERE state='held'").fetchall():
                    held_ids.add(str(row["id"]))
                    try:
                        folders = lease_folders(row["kind"], row["scope"],
                                                row["tmp_dir"], self._environ)
                    except ifc.InterfaceRefused:
                        # a scope that names no folder (a dot component in a
                        # session scope) protects nothing (S4-O32 Q-6)
                        continue
                    for folder in folders:
                        try:
                            folder_key = _path_key(folder, "move_unleased")
                        except ifc.InterfaceRefused:
                            raise ifc.InterfaceRefused(
                                INTERFACE, "move_unleased", ifc.LEASE_HELD,
                                f"a held lease ({row['id']}) names a folder that "
                                f"cannot be read: {folder!r}") from None
                        if _under(key, folder_key):
                            raise ifc.InterfaceRefused(
                                INTERFACE, "move_unleased", ifc.LEASE_HELD,
                                f"a held lease names {folder} ({row['id']})")
                # What is alive is asked again inside the lock that moves, by
                # the plan's own function: a session row (or its lease) taken
                # between the plan and this move keeps its folder (AE-5).
                try:
                    sessions_root = paths.get("sessions", self._environ)
                    session_rows = [dict(one) for one in conn.execute(
                        "SELECT sid, state, lease_id FROM sessions").fetchall()]
                except (sqlite3.Error, OSError) as exc:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "move_unleased", ifc.LEASE_INVALID,
                        f"the sessions table cannot be read; nothing was "
                        f"moved ({type(exc).__name__}: {exc})") from None
                why = session_keeps(source, sessions_root, session_rows,
                                    held_ids)
                if why is not None:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "move_unleased", ifc.LEASE_HELD, why)
                if sweeper.is_reparse_point(source) \
                        or _file_id(source) != ident:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "move_unleased", ifc.LEASE_INVALID,
                        f"{source} is not the entry that was checked; nothing "
                        f"was moved")
                moved = True
                try:
                    (move or os.rename)(
                        sweeper.extended_path(source),
                        sweeper.extended_path(destination))
                except OSError:
                    moved = False
                    raise
        except BaseException:
            if moved and os.path.lexists(sweeper.extended_path(destination)) \
                    and not os.path.lexists(sweeper.extended_path(source)):
                try:
                    os.rename(sweeper.extended_path(destination),
                              sweeper.extended_path(source))
                except OSError:
                    pass
            raise

    def sweep_trash(self, older_than_days=14):
        """Delete only what `.trash` holds with a sidecar, after its limit (B).

        An entry goes only when its sidecar names a released or reclaimed lease
        of this store, its name begins with that lease id, it is a real folder,
        and the close time **in the sidecar** — never the folder's mtime — is
        older than the limit. No sidecar or an unreadable one: kept and reported;
        the sidecar goes last. `lease_invalid` below one day, for infinity or
        NaN, or for a `.trash` that is not a real folder.
        """
        self._require_open("sweep_trash")
        try:
            days = float(older_than_days)
        except (TypeError, ValueError):
            days = 0.0
        if not math.isfinite(days) or days < 1:
            raise ifc.InterfaceRefused(
                INTERFACE, "sweep_trash", ifc.LEASE_INVALID,
                f"older_than_days is {older_than_days!r}; a sweep never deletes "
                f"inside a day, and infinity or NaN is not a limit")
        root = self._root("sweep_trash")
        trash = Path(root) / TRASH_NAME
        if not os.path.lexists(sweeper.extended_path(trash)):
            return []
        if sweeper.is_reparse_point(trash) or not trash.is_dir():
            raise ifc.InterfaceRefused(
                INTERFACE, "sweep_trash", ifc.LEASE_INVALID,
                f"{trash} is not a real folder; a sweep never reads through one")
        cutoff = time.time() - days * 86400
        try:
            names = sorted(os.listdir(sweeper.extended_path(trash)))
        except OSError as exc:
            raise ifc.InterfaceRefused(INTERFACE, "sweep_trash", ifc.LEASE_INVALID,
                                       f"{trash} cannot be listed: {exc}") from None
        report = []
        for name in names:
            entry = trash / name
            try:
                if name.lower().endswith(".json"):
                    if not os.path.lexists(sweeper.extended_path(entry)):
                        continue          # dropped with the entry just now
                    if os.path.lexists(sweeper.extended_path(trash / name[:-5])):
                        continue          # its entry reports on it
                    why = self._lone_sidecar(entry, cutoff, days)
                    report.append({"path": str(entry), "action": "removed" if why is None
                                   else "kept", "detail": why or ""})
                    continue
                why = self._untouchable(entry, cutoff, days)
            except Exception as exc:      # one entry never stops a sweep
                report.append({"path": str(entry), "action": "kept",
                               "detail": f"its sidecar cannot be read: "
                                         f"{type(exc).__name__}"})
                continue
            if why is None:
                _make_writable(entry)
                sweeper.apply({"removed": [{"path": str(entry)}]})
                if os.path.lexists(sweeper.extended_path(entry)):
                    why = "removed in part; run again"
                else:
                    try:
                        os.remove(sweeper.extended_path(self._sidecar(entry)))
                    except OSError:
                        pass
                    report.append({"path": str(entry), "action": "removed",
                                   "detail": ""})
                    continue
            report.append({"path": str(entry), "action": "kept", "detail": why})
        return report

    def _lone_sidecar(self, entry, cutoff, days):
        """Why a sidecar with no entry stays, or None when it may go by its time."""
        if sweeper.is_reparse_point(entry):
            return "a link or junction is never followed"
        side = self._sidecar_read(entry)
        if side is None:
            return "no sidecar, or one that cannot be read"
        at = side.get("at")
        try:
            closed = datetime.strptime(at, TIME_FORMAT).replace(
                tzinfo=timezone.utc).timestamp()
        except (TypeError, ValueError):
            return f"its close time {at!r} is not {TIME_EXAMPLE}"
        if closed >= cutoff:
            return f"closed less than {int(days)} day(s) ago"
        try:
            os.remove(sweeper.extended_path(entry))
        except OSError as exc:
            return f"it cannot be removed: {type(exc).__name__}"
        return None

    def _untouchable(self, entry, cutoff, days):
        """Why the sweep leaves this entry alone, or None when it may delete it."""
        side = self._sidecar_read(entry)
        if side is None:
            return "no sidecar, or one that cannot be read"
        if side.get("swept") is not None:
            # STO-1 / S4-O10: a class sweep's own trash entry has no lease --
            # the sidecar names the class it left and the moment it left, and
            # only that time is read
            return self._swept_entry(entry, side, cutoff, days)
        lease_id, at = side.get("lease"), side.get("at")
        if not isinstance(lease_id, str) or not lease_id:
            return "the sidecar names no lease"
        if not isinstance(at, str):
            return "the sidecar records no close time"
        try:
            closed = datetime.strptime(at, TIME_FORMAT).replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            return f"the sidecar's close time {at!r} is not {TIME_EXAMPLE}"
        if closed >= cutoff:
            return f"closed less than {int(days)} day(s) ago"
        row = self._conn.execute("SELECT id, state FROM leases WHERE id=?",
                                 (lease_id,)).fetchone()
        if row is None or row["state"] not in ("released", "reclaimed"):
            return "no released or reclaimed lease of this store recorded it"
        if not entry.name.startswith(lease_id + "-"):
            return "the name does not belong to its lease"
        if sweeper.is_reparse_point(entry):
            return "a link or junction is never followed"
        if not entry.is_dir():
            return "not a real folder"
        return None

    def _swept_entry(self, entry, side, cutoff, days):
        """Why a class sweep's trash entry stays, or None when it may go.

        The sidecar of a class sweep states `swept: <class>` and the moment the
        entry left its root. Its own class name prefixes the trash entry, so a
        row never belongs to another class's sweep; the close time is the
        sidecar's, never the folder's.
        """
        kind = side.get("swept")
        if not isinstance(kind, str) or kind not in sweeper.SWEEPABLE_CLASSES:
            return "the sidecar names no class this store sweeps"
        at = side.get("at")
        try:
            closed = datetime.strptime(at, TIME_FORMAT).replace(
                tzinfo=timezone.utc).timestamp()
        except (TypeError, ValueError):
            return f"the sidecar's sweep time {at!r} is not {TIME_EXAMPLE}"
        if closed >= cutoff:
            return f"swept less than {int(days)} day(s) ago"
        if not entry.name.startswith(kind + "-"):
            return "the name does not belong to its class"
        if sweeper.is_reparse_point(entry):
            return "a link or junction is never followed"
        try:
            info = os.lstat(sweeper.extended_path(entry))
        except OSError:
            return "not a real file or folder"
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            return "not a real file or folder"
        return None

    def acquire_slot(self, lane, session_id, agent, ttl_seconds, lease_id=None,
                     note=None):
        """One slot of the dynamic cap (GOV-6).

        `lease_held` (this session holds a slot), `argument_missing` (no lane or
        session; a `lease_id` that is not a held lease — should-fix 6),
        `lock_held`. `note` is what the caller knows about the slot's origin and
        is written with the row: the cap meter records the reading the start was
        taken under, so two starts in one second are still ordered by fact and
        not by a timestamp that cannot tell them apart (S3-O19). The slot
        records the `session` lease it belongs to: the
        `lease_id` the caller names, or the held lease of kind `session` whose
        scope is this session id, compared with the same case-folded rule the
        key uses (should-fix 9). Both lookups run inside the transaction that
        inserts the slot.
        """
        if not lane or not session_id:
            raise ifc.InterfaceRefused(INTERFACE, "acquire_slot",
                                       ifc.ARGUMENT_MISSING,
                                       "a slot names its lane and its session")
        lane = _text(lane, "acquire_slot", "a lane")
        session_id = _text(session_id, "acquire_slot", "a session")
        if note is not None:
            note = _text(note, "acquire_slot", "a note")
        ttl = self._ttl(ttl_seconds, "acquire_slot")
        now = self._now()
        slot_id = "slot-" + uuid.uuid4().hex
        with self._writing("acquire_slot") as conn:
            if lease_id is None:
                row = conn.execute(
                    "SELECT id FROM leases WHERE kind='session' "
                    "AND lower(scope)=lower(?) AND state='held' "
                    "ORDER BY granted_at, id", (session_id,)).fetchone()
                link = row["id"] if row else None
            else:
                row = conn.execute(
                    "SELECT id, kind FROM leases WHERE id=? AND state='held'",
                    (lease_id,)).fetchone()
                if row is None or row["kind"] != "session":
                    raise ifc.InterfaceRefused(
                        INTERFACE, "acquire_slot", ifc.ARGUMENT_MISSING,
                        f"{lease_id!r} is not a held session lease; a slot "
                        f"links a session lease and nothing else")
                link = lease_id
            try:
                conn.execute(
                    "INSERT INTO slot_leases(id, lane, session_id, agent, "
                    "lease_id, taken_at, ends_at, state, note) VALUES(?, ?, ?, "
                    "?, ?, ?, ?, 'held', ?)",
                    (slot_id, lane, session_id, agent, link, now,
                     self._ends_at(now, ttl, "acquire_slot") if ttl else None,
                     note))
            except sqlite3.IntegrityError as exc:
                raise (self._conflict("acquire_slot", exc) or exc) from None
        return self._slot(slot_id)

    def _slot(self, slot_id):
        self._require_open("slot")
        row = self._conn.execute("SELECT * FROM slot_leases WHERE id=?",
                                 (slot_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused(INTERFACE, "read", ifc.LEASE_NOT_HELD,
                                       f"{slot_id!r} is not a slot")
        return ifc.SlotLease(row["id"], row["lane"], row["session_id"],
                             row["agent"], row["taken_at"], row["ends_at"],
                             row["state"])

    def slot_link(self, slot_id):
        """The lease a slot belongs to, or None (the frozen SlotLease has no
        field for it; `slot_leases.lease_id` carries it)."""
        self._require_open("slot_link")
        row = self._conn.execute("SELECT lease_id FROM slot_leases WHERE id=?",
                                 (slot_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused(INTERFACE, "slot_link",
                                       ifc.LEASE_NOT_HELD)
        return row["lease_id"]

    def _session_evidence(self, conn, slot):
        """The processes of the session a slot belongs to, as the store has them.

        The evidence is the process rows of **every** held `session` lease for
        session id (newest first) **and** of the lease the slot
        names: a slot whose named link is alive is held, whatever the session's
        own lease says (round 5, C5). Any **held** lease in that list without a
        process row is doubt, not death, so the whole answer reads as `None` and
        the caller refuses (round 6, item 2); a released linked lease without
        rows is ignored. No row at all is no evidence either.
        """
        rows = conn.execute(
            "SELECT id FROM leases WHERE kind='session' AND state='held' "
            "AND lower(scope)=lower(?) ORDER BY granted_at DESC, id DESC",
            (slot["session_id"],)).fetchall()
        ids = [one["id"] for one in rows]
        if slot["lease_id"] and slot["lease_id"] not in ids:
            ids.append(slot["lease_id"])      # the named link is evidence too
        if not ids:
            return None, None
        seen = []
        for lease_id in ids:
            rows = conn.execute(
                "SELECT pid, created_at FROM lease_processes WHERE lease_id=? "
                "ORDER BY pid", (lease_id,)).fetchall()
            held = conn.execute("SELECT state FROM leases WHERE id=?",
                                (lease_id,)).fetchone()
            if not rows and held is not None and held["state"] == "held":
                # a held session lease without a process row is doubt, not death
                # (round 6, item 2)
                return lease_id, None
            for one in rows:
                row = (one["pid"], one["created_at"])
                if row not in seen:
                    seen.append(row)
        if not seen:
            return ids[0], None
        return ids[0], seen

    def reclaim_slot(self, slot_id, live=()):
        """Free an ended slot whose session is gone (GOV-6).

        `lease_not_held` (no such held slot), `lease_not_expired` (its end time
        has not passed; a slot without one is released, never reclaimed),
        `lease_child_alive` / `lease_child_unreadable` (the session lease it
        belongs to, or a supplied process, is alive or unreadable; a linked
        lease with no process is unreadable, not dead),
        `argument_missing` (no slot id; no session lease and no process
        supplied), `lock_held`.

        The session's processes and their liveness are read first; inside one
        transaction the slot row, its end time, its link and the session's
        process rows are read again and compared before the write.
        """
        if not slot_id:
            raise ifc.InterfaceRefused(INTERFACE, "reclaim_slot",
                                       ifc.ARGUMENT_MISSING)
        self._require_open("reclaim_slot")
        supplied = [self._checked(one, "reclaim_slot") for one in (live or ())]
        for _attempt in range(3):
            row = self._conn.execute("SELECT * FROM slot_leases WHERE id=?",
                                     (slot_id,)).fetchone()
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(INTERFACE, "reclaim_slot",
                                           ifc.LEASE_NOT_HELD)
            if not row["ends_at"]:
                raise ifc.InterfaceRefused(
                    INTERFACE, "reclaim_slot", ifc.LEASE_NOT_EXPIRED,
                    "a slot with no end time is released, never reclaimed")
            if _parse(row["ends_at"], "reclaim_slot") > _parse(
                    self._now(), "reclaim_slot"):
                raise ifc.InterfaceRefused(
                    INTERFACE, "reclaim_slot", ifc.LEASE_NOT_EXPIRED,
                    f"the slot ends at {row['ends_at']}")
            linked, observed = self._session_evidence(self._conn, row)
            if observed is None:
                if not row["lease_id"] and not supplied:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "reclaim_slot", ifc.ARGUMENT_MISSING,
                        "this slot names no session lease and no process was "
                        "supplied: there is no evidence that its session is "
                        "gone")
                if row["lease_id"] or linked:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "reclaim_slot", ifc.LEASE_CHILD_UNREADABLE,
                        "the session lease records no process, so its death "
                        "cannot be shown")
                observed = []
            expected = list(observed)
            recorded = [ifc.ProcessIdentity(pid, created)
                        for pid, created in observed]
            self._refuse_living(recorded, supplied, "reclaim_slot")
            fresh = True
            with self._writing("reclaim_slot") as conn:
                again = conn.execute("SELECT * FROM slot_leases WHERE id=?",
                                     (slot_id,)).fetchone()
                if again is None or again["state"] != "held" \
                        or again["ends_at"] != row["ends_at"] \
                        or again["lease_id"] != row["lease_id"] \
                        or (self._session_evidence(conn, again)[1]
                            or []) != expected:
                    fresh = False
                else:
                    cursor = conn.execute(
                        "UPDATE slot_leases SET state='reclaimed' "
                        "WHERE id=? AND state='held'", (slot_id,))
                    if cursor.rowcount != 1:
                        fresh = False
                    else:
                        return self._slot(slot_id)
            if not fresh:
                continue
        raise ifc.InterfaceRefused(
            INTERFACE, "reclaim_slot", ifc.LEASE_NOT_HELD,
            "the slot kept changing while it was checked; nothing was written")

    def release_slot(self, slot_id, session_id):
        """Release a slot; `lease_not_held` when the caller is not the holder."""
        if not slot_id or not session_id:
            raise ifc.InterfaceRefused(INTERFACE, "release_slot",
                                       ifc.ARGUMENT_MISSING)
        with self._writing("release_slot") as conn:
            cursor = conn.execute(
                "UPDATE slot_leases SET state='released' "
                "WHERE id=? AND session_id=? AND state='held'",
                (slot_id, session_id))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(INTERFACE, "release_slot",
                                           ifc.LEASE_NOT_HELD,
                                           "not a held slot of this session")
        return self._slot(slot_id)

    def held_slots(self, lane=None):
        """Held slots, never None; `[]` is a legitimate answer.

        A slot whose end time has passed is still `held` until `release_slot` or
        `reclaim_slot` ends it, so the caller that pages on slots sees it.
        """
        self._require_open("held_slots")
        rows = self._conn.execute(
            "SELECT * FROM slot_leases WHERE state='held' "
            "ORDER BY taken_at, id").fetchall()
        slots = [ifc.SlotLease(row["id"], row["lane"], row["session_id"],
                               row["agent"], row["taken_at"], row["ends_at"],
                               row["state"]) for row in rows]
        return [slot for slot in slots if lane is None or slot.lane == lane]

    # -- the page source --------------------------------------------------
    def overdue(self, now=None, grace_seconds=DEFAULT_GRACE_SECONDS):
        """Leases held past their end beyond the grace, as page rows (STO-2).

        One row per held lease: `page="lease_overdue"` with
        `overdue_seconds`, or `page="lease_unreadable"` when that row's end
        time cannot be read — one bad row is reported as such and never hides
        the others. The delivery is S7a's (4.3a item 2); this is the fact.
        `[]` is a legitimate answer and is never `None`.
        """
        self._require_open("overdue")
        current = _parse(now if now is not None else self._now(), "overdue")
        grace = self._ttl(grace_seconds, "overdue")
        rows = self._conn.execute(
            "SELECT * FROM leases WHERE state='held' ORDER BY granted_at, id"
        ).fetchall()
        pages = []
        for row in rows:
            base = {"lease_id": row["id"], "kind": row["kind"],
                    "scope": row["scope"], "owner_id": row["owner_id"],
                    "ends_at": row["ends_at"]}
            try:
                past = (current - _parse(row["ends_at"], "overdue")
                        ).total_seconds()
            except ifc.InterfaceRefused as exc:
                base.update({"page": "lease_unreadable", "overdue_seconds": None,
                             "detail": exc.detail})
                pages.append(base)
                continue
            if past > grace:
                base.update({"page": "lease_overdue",
                             "overdue_seconds": int(past)})
                pages.append(base)
        return pages
