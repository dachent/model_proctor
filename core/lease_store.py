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
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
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

# Where a close moves a tree before deleting it: inside the same class root, so
# the move is one rename on one volume and either happens or does not.
TRASH_NAME = ".trash"
CLOSING = "closing: "

# What `git` is allowed to run for us: no hooks, no fsmonitor, no filters.
GIT_TIMEOUT = 120

OVERDUE_GRACE_SECONDS = 900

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


# ---------------------------------------------------------------------------
# Paths: one spelling per folder, and the rule for what a close may touch.
# ---------------------------------------------------------------------------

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


def _path_key(value, call="acquire", paths_ok=True):
    """The one *spelling* two references to one folder share.

    8.3 names expanded, case folded, `\\\\?\\` and `/` folded, `.` and `..`
    collapsed, and the trailing dots and spaces Windows ignores removed per
    component — so `C:\\w\\a`, `c:/w/a/`, `\\\\?\\C:\\w\\a` and `C:\\w\\a.` are
    one key. A **link is not followed**: a folder reached through a junction is
    a different key, and `_first_link` refuses such a folder (B2). A relative
    or empty path has no key.
    """
    text = _text(value, call, "a worktree path", paths_ok=paths_ok).strip()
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
    return os.path.normcase(_long(text)).rstrip("\\")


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
    """Living descendants of `pids` that are younger than their parent.

    `created` maps a recorded pid to its creation time. Windows keeps the
    parent id in the child after the parent exits, so this finds a grandchild
    that outlived its parent — but a number that was reused can make an
    unrelated, *older* process look like a child, so a candidate whose creation
    time is not later than its parent's is not a descendant (should-fix 8).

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
            for child in children.get(parent, ()):
                if child in seen:
                    continue
                seen.add(child)
                running = _running(child)
                child_created = ifc.process_creation_time(child)
                if running is False:
                    continue                  # exited: a dead tree, not a hold
                if running is None or child_created is None:
                    unreadable.append(child)
                elif parent_created and _creation_shape(parent_created) \
                        and child_created <= parent_created:
                    continue                  # older than its "parent": a reuse
                else:
                    found.append(child)
                later.append((child, child_created))
        queue = later
        depth += 1
    return sorted(found), sorted(unreadable)


def _creation_shape(value):
    """True for a Windows FILETIME rendered as decimal text."""
    return isinstance(value, str) and value.isdigit() and 0 < len(value) <= 20


# ---------------------------------------------------------------------------
# git: the lead's ruling on unsaved work.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# git: the lead's ruling on unsaved work (part B).
# ---------------------------------------------------------------------------

def _git_env():
    """A clean environment: nothing inherited that could point git elsewhere."""
    keep = ("PATH", "SystemRoot", "SYSTEMROOT", "SystemDrive", "COMSPEC", "TEMP",
            "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA",
            "LOCALAPPDATA", "PATHEXT", "WINDIR", "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE", "OS")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C.UTF-8"
    return env


def _git_exe():
    return shutil.which("git")


def _git_run(exe, cwd, *args, timeout=GIT_TIMEOUT):
    """One read-only git call with nothing the repository can execute."""
    try:
        return subprocess.run(
            [exe, "--no-optional-locks", "-c", "core.hooksPath=" + os.devnull,
             "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
             "-c", "gc.auto=0", "-c", "maintenance.auto=false",
             "-c", "core.quotepath=false", "-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="surrogateescape", env=_git_env(), timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _filter_names(exe, cwd):
    """Every filter name the repository configures, so each can be neutralised."""
    listing = _git_run(exe, cwd, "config", "--list", "--local")
    names = set()
    if listing is None or listing.returncode != 0:
        return names
    for line in listing.stdout.splitlines():
        if line.startswith("filter."):
            name = line[len("filter."):].split(".", 1)[0]
            if name:
                names.add(name)
    return names


def _git_read(exe, cwd, *args):
    """A git call with every configured filter's command emptied first."""
    base = ["--no-optional-locks", "-c", "core.hooksPath=" + os.devnull,
            "-c", "core.fsmonitor=false"]
    for name in sorted(_filter_names(exe, cwd)):
        base += ["-c", f"filter.{name}.clean=", "-c", f"filter.{name}.smudge=",
                 "-c", f"filter.{name}.process="]
    try:
        return subprocess.run(
            [exe, *base, "-c", "core.quotepath=false", "-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="surrogateescape", env=_git_env(), timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None


def _repositories(tree):
    """Every git repository in `tree`, as (path, git_data_inside, ignored)."""
    found = []
    stack = [Path(tree)]
    seen = set()
    while stack:
        folder = stack.pop()
        key = os.path.normcase(os.path.abspath(str(folder)))
        if key in seen:
            continue
        seen.add(key)
        marker = folder / ".git"
        if os.path.lexists(sweeper.extended_path(marker)):
            found.append(folder)
            # a repository's own .git is never walked, but nested working trees
            # (submodules, untracked repositories) are
        try:
            with os.scandir(sweeper.extended_path(folder)) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if sweeper.is_reparse_point(entry.path):
                        continue
                    stack.append(Path(entry.path))
        except OSError:
            continue
    return found


def _git_data_dir(exe, repo):
    """Where this repository's git data lives (inside or outside the tree)."""
    marker = repo / ".git"
    if marker.is_dir():
        return marker
    answer = _git_read(exe, repo, "rev-parse", "--absolute-git-dir")
    if answer is None or answer.returncode != 0:
        return None
    return Path(answer.stdout.strip())


def _in_progress(exe, repo):
    """A merge, rebase, cherry-pick or bisect in progress, or None."""
    gitdir = _git_data_dir(exe, repo)
    if gitdir is None:
        return "its git directory cannot be read"
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
                 "rebase-merge", "rebase-apply", "sequencer"):
        if os.path.lexists(sweeper.extended_path(gitdir / name)):
            return name.rstrip("_").replace("-", " ")
    return None


def _unsaved(tree, exe=None):
    """What the ruling protects in this tree: None, or (kind, detail).

    Every repository under `tree` is checked: one whose git data lies inside is
    held to "every reachable commit is on a remote-tracking branch"; one whose
    git data lies outside keeps its commits (they survive the delete) but a
    detached HEAD refuses. Both refuse uncommitted or untracked, non-ignored
    files and a merge, rebase, cherry-pick or bisect in progress.
    """
    exe = exe or _git_exe()
    if exe is None:
        return ("git-unknown", "git is not on PATH, so the tree cannot be read")
    repos = _repositories(tree)
    if not repos:
        return None
    notes = []
    outside = os.path.normcase(os.path.abspath(str(tree)))
    for repo in repos:
        gitdir = _git_data_dir(exe, repo)
        if gitdir is None:
            return ("git-unknown", f"{repo}: its git directory cannot be read")
        git_path = os.path.normcase(os.path.abspath(str(gitdir)))
        inside = git_path == outside or git_path.startswith(outside + os.sep)
        busy = _in_progress(exe, repo)
        if busy is not None:
            return ("unsaved", f"{repo}: {busy} in progress")
        head = _git_read(exe, repo, "rev-parse", "--verify", "--quiet", "HEAD")
        unborn = head is None or head.returncode != 0
        dirty = _git_read(exe, repo, "status", "--porcelain", "--untracked-files=all",
                          "--ignored=no")
        if dirty is None or dirty.returncode != 0:
            return ("git-unknown", f"{repo}: git did not answer")
        changed = [line for line in dirty.stdout.splitlines() if line.strip()]
        if changed:
            return ("unsaved", f"{repo}: " + "; ".join(changed[:5])
                    + (f" (+{len(changed) - 5} more)" if len(changed) > 5 else ""))
        if unborn:
            continue                      # an unborn HEAD with no files is clean
        if inside:
            ahead = _git_read(exe, repo, "rev-list", "--count", "--all",
                              "--not", "--remotes")
            if ahead is None or ahead.returncode != 0:
                return ("git-unknown", f"{repo}: git did not answer")
            try:
                count = int(ahead.stdout.strip() or "0")
            except ValueError:
                return ("git-unknown", f"{repo}: git printed "
                                       f"{ahead.stdout.strip()!r}")
            if count > 0:
                return ("unpushed", f"{repo}: {count} commit(s) reachable from a "
                                    f"branch, tag, stash or HEAD are on no "
                                    f"remote-tracking branch")
        else:
            branch = _git_read(exe, repo, "symbolic-ref", "--quiet", "HEAD")
            if branch is None or branch.returncode != 0:
                return ("detached", f"{repo}: a detached HEAD on no branch, and "
                                    f"its git data lives outside the tree")
        if notes:
            continue
    return None


def _git_registration(exe, tree):
    """The common git dir of a linked worktree, and whether it is locked."""
    marker = Path(str(tree)) / ".git"
    if not os.path.isfile(sweeper.extended_path(marker)):
        return None, False
    try:
        text = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None, False
    if not text.lower().startswith("gitdir:"):
        return None, False
    gitdir = text.split(":", 1)[1].strip()
    if not os.path.isabs(gitdir):
        gitdir = os.path.join(str(tree), gitdir)
    worktrees = Path(os.path.abspath(gitdir))
    if worktrees.parent.name != "worktrees":
        return None, False
    locked = os.path.lexists(sweeper.extended_path(worktrees / "locked"))
    return worktrees.parent.parent, locked


def _make_writable(tree):
    """Clear the read-only bit so the sweeper can remove (links are not walked)."""
    stack = [str(tree)]
    while stack:
        current = stack.pop()
        extended = sweeper.extended_path(current)
        try:
            info = os.lstat(extended)
        except OSError:
            continue
        is_link = sweeper.is_reparse_point(current)
        mode = stat.S_IWRITE | stat.S_IREAD
        if stat.S_ISDIR(info.st_mode) and not is_link:
            mode |= stat.S_IEXEC
        try:
            os.chmod(extended, mode)
        except OSError:
            pass
        if not stat.S_ISDIR(info.st_mode) or is_link:
            continue
        try:
            with os.scandir(extended) as entries:
                for entry in entries:
                    if not sweeper.is_reparse_point(entry.path):
                        stack.append(entry.path)
        except OSError:
            continue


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
        if isinstance(value, bool) or not isinstance(value, int):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"a process id is a whole number, not {type(value).__name__}")
        if not 1 <= value <= _MAX_PID:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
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
        """Write one process row; the identity rule is the caller's decision.

        `observed` is what the caller saw for this pid inside its transaction
        (`_NO_ROW` when it saw none), so a row that changed under it is refused
        rather than silently merged.
        """
        pid = self._identity(process, call)
        if observed is _NO_ROW:
            current = conn.execute(
                "SELECT created_at FROM lease_processes "
                "WHERE lease_id=? AND pid=?", (lease_id, pid)).fetchone()
            if current is not None:
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_NOT_HELD,
                    f"pid {pid} appeared on the lease while it was checked")
            conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
                "VALUES(?, ?, ?, ?)",
                (lease_id, pid, process.created_at, role))
            return
        cursor = conn.execute(
            "UPDATE lease_processes SET created_at=?, role=COALESCE(?, role) "
            "WHERE lease_id=? AND pid=? AND created_at IS ?",
            (process.created_at, role, lease_id, pid, observed))
        if cursor.rowcount != 1:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_NOT_HELD,
                f"pid {pid} changed on the lease while it was checked")

    @staticmethod
    def _state_of(process):
        """alive / dead / unreadable for one identity (4.3a item 6)."""
        if not process.readable:
            return "unreadable"
        running = _running(int(process.pid))
        if running is None:
            return "unreadable"
        if not running:
            return "dead"
        if not _creation_shape(process.created_at):
            return "unreadable"
        current = ifc.process_creation_time(int(process.pid))
        if current is None:
            return "unreadable"
        return "alive" if current == process.created_at else "dead"

    def _children_alive(self, processes):
        """The first living descendant of `processes`, or None.

        Returns ("alive", pid) / ("unreadable", pid) / ("none", None). A
        snapshot that cannot be taken is unreadable, never "no children"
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
            return ("alive", found[0])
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
        if row["kind"] == "worktree" and row["tmp_dir"]:
            try:
                return _path_key(row["tmp_dir"], "read") == _path_key(wanted,
                                                                     "read")
            except ifc.InterfaceRefused:
                return False
        return False

    # -- worktree folder keys --------------------------------------------
    def _folder_key(self, row):
        if row["kind"] != "worktree" or not row["tmp_dir"]:
            return None
        try:
            return _path_key(row["tmp_dir"], "read")
        except ifc.InterfaceRefused:
            return None

    def _other_folders(self, key, exclude=None, conn=None):
        """Held or expired worktree folders that are `key` or overlap it.

        Called with the writing transaction's connection, so the answer is the
        one the insert is decided on (N1).
        """
        connection = conn if conn is not None else self._conn
        clashes = []
        for row in connection.execute(
                "SELECT * FROM leases WHERE state IN ('held', 'expired') "
                "AND kind='worktree' AND tmp_dir IS NOT NULL").fetchall():
            if exclude is not None and row["id"] == exclude:
                continue
            other = self._folder_key(row)
            if other is not None and _under(key, other):
                clashes.append((row["id"], row["tmp_dir"]))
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

        A remote-write scope is `owner/name`; a worktree scope that is a path
        (a lease with no `tmp_dir`, or one whose scope names the folder) is the
        path's key; every other scope is the caller's text, and the schema's
        index folds its case.
        """
        if kind == "remote_write":
            return _repo_scope(scope, call)
        if kind == "worktree":
            text = scope.strip()
            looks_like_path = (tmp_dir is None and
                               (os.path.isabs(text) or text.startswith("\\?\\")))
            if looks_like_path:
                return _path_key(text, call)
        return scope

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
        ttl = self._ttl(ttl_seconds, "acquire")
        folder = None
        if tmp_dir is not None:
            folder = _path_key(tmp_dir, "acquire")
        scope = self._scope_of(kind, scope, folder, "acquire")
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
        with self._writing("acquire") as conn:
            if folder is not None and kind == "worktree":
                clashes = self._other_folders(folder, conn=conn)
                if clashes:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "acquire", ifc.LEASE_HELD,
                        f"another lease holds an overlapping folder: "
                        f"{clashes[0][1]} ({clashes[0][0]})")
            try:
                conn.execute(
                    "INSERT INTO leases(id, kind, scope, owner_id, tmp_dir, "
                    "granted_at, ends_at, state) VALUES(?, ?, ?, ?, ?, ?, ?, "
                    "'held')",
                    (lease_id, kind, scope, owner_id, folder, now,
                     self._ends_at(now, ttl, "acquire")))
            except sqlite3.IntegrityError as exc:
                raise (self._conflict("acquire", exc) or exc) from None
            for process in processes or ():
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
        pid = self._identity(process, "add_process")
        existing = self._conn.execute(
            "SELECT created_at FROM lease_processes WHERE lease_id=? AND pid=?",
            (lease_id, pid)).fetchone()
        observed = None if existing is None else existing["created_at"]
        live = False
        if observed is not None and observed != process.created_at:
            live = self._state_of(ifc.ProcessIdentity(pid, observed)) == "alive"
        with self._writing("add_process") as conn:
            row = conn.execute("SELECT state FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(INTERFACE, "add_process",
                                           ifc.LEASE_NOT_HELD)
            again = conn.execute(
                "SELECT created_at FROM lease_processes "
                "WHERE lease_id=? AND pid=?", (lease_id, pid)).fetchone()
            now_there = None if again is None else again["created_at"]
            if now_there != observed:
                raise ifc.InterfaceRefused(
                    INTERFACE, "add_process", ifc.LEASE_NOT_HELD,
                    f"pid {pid} changed on the lease while it was checked")
            if live:
                raise ifc.InterfaceRefused(
                    INTERFACE, "add_process", ifc.LEASE_INVALID,
                    f"pid {pid} is alive as "
                    f"{ifc.ProcessIdentity(pid, observed).as_dict()}; a live "
                    f"process is not re-identified")
            self._record_process(
                conn, lease_id, process, role, "add_process",
                observed=now_there if now_there is not None else _NO_ROW)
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

        The recorded processes are kept and the supplied ones added, as
        evidence; a worktree folder that is still on disk is *recorded* in the
        note, and is not deleted (B4). An entry in the lead's list that cannot
        be read as a process is **recorded in the note** as an observation and
        the lease is still freed (should-fix 11): nothing the lead passes can
        stop a stuck lease from being released.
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
        usable, unusable = [], []
        for entry in process_list or ():
            if isinstance(entry, ifc.ProcessIdentity):
                try:
                    self._identity(entry, "release_overdue")
                except ifc.InterfaceRefused:
                    unusable.append(repr(entry))
                else:
                    usable.append(entry)
            else:
                unusable.append(repr(entry))
        leftover = self._leftover(row)
        notes = []
        if leftover:
            notes.append(f"leftover at release: {leftover}")
        if unusable:
            notes.append("unreadable at release: " + ", ".join(unusable[:5]))
        note = "; ".join(notes) if notes else None
        with self._writing("release_overdue") as conn:
            row = conn.execute("SELECT state FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(
                    INTERFACE, "release_overdue", ifc.LEASE_NOT_HELD,
                    "the lease ended while it was checked")
            for entry in usable:
                self._record_process(conn, lease_id, entry, None,
                                     "release_overdue")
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

    def reclaim(self, lease_id, live):
        """Reclaim an expired lease whose processes are gone.

        `lease_not_held` (no such held lease, or a worktree folder still on
        disk), `lease_not_expired`, `lease_child_alive` (a recorded process, a
        supplied one, or a living descendant of either), `lease_child_unreadable`
        (an identity without a usable creation time, an unobservable process, a
        snapshot that cannot be taken), `argument_missing`, `lock_held`.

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
            if not self._expired(row, now, "reclaim"):
                raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                           ifc.LEASE_NOT_EXPIRED,
                                           f"the lease ends at {row['ends_at']}")
            observed = self._recorded(self._conn, lease_id)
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
        state, pid = self._children_alive(everything)
        if state == "unreadable":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_CHILD_UNREADABLE,
                f"the process snapshot cannot be read"
                + (f" for pid {pid}" if pid else "")
                + "; a descendant cannot be ruled out")
        if state == "alive":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_CHILD_ALIVE,
                f"pid {pid} is a living descendant of a recorded process")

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
    def _trash_root(self, root):
        return Path(root) / TRASH_NAME

    def _trash_path_of(self, note):
        """The trash entry a closing lease recorded, or None."""
        if note and note.startswith(CLOSING):
            return note[len(CLOSING):].strip() or None
        return None

    def _trash_entries(self, root, lease_id):
        folder = self._trash_root(root)
        try:
            names = os.listdir(sweeper.extended_path(folder))
        except OSError:
            return []
        return sorted(folder / name for name in names
                      if name.startswith(lease_id + "-"))

    def _leftover(self, row):
        """The worktree folder a close still has to deal with, or None."""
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
        source = conn if conn is not None else self._conn
        fresh = source.execute("SELECT kind, tmp_dir FROM leases WHERE id=?",
                               (row["id"],)).fetchone()
        leftover = self._leftover(fresh if fresh is not None else row)
        if leftover is None:
            return
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_NOT_HELD,
            f"leftover worktree at {leftover}: it is still on disk, so the "
            f"scope is not freed under it; close_worktree removes it, and the "
            f"lead's release_overdue frees the lease and records it")

    def _worktree_checks(self, row, key, root, root_key, call):
        """Every path fact the close depends on, read before any transaction."""
        if key == root_key:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"{row['tmp_dir']} is the worktree class root itself, not a "
                f"tree in it")
        if not _within_key(key, root_key):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"{row['tmp_dir']} is not inside the worktree class root {root}")
        found = paths.root_of(Path(key), environ=self._environ)
        if found is None or found[0] != "wt":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"{row['tmp_dir']} resolves outside the worktree class root "
                f"({found[0] if found else 'no declared root'})")
        link = _first_link(root, row["tmp_dir"])
        if link is not None:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"{row['tmp_dir'] if link == 'outside' else link} is a link "
                f"between the worktree root and the tree; a close never "
                f"removes through one")
        clashes = self._other_folders(key, exclude=row["id"])
        if clashes:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"{row['tmp_dir']} is one folder with another held lease's "
                f"tree: {clashes[0][1]} ({clashes[0][0]})")

    def close_worktree(self, lease_id, owner_id, reason=None,
                       discard_unsaved=False):
        """Close a worktree lease: check, move the tree aside, release, delete.

        `lease_not_held` (not a held lease of this owner; a recorded process is
        alive; the tree could not be moved aside), `lease_invalid` (the folder
        is the class root or outside it, a link lies between the root and the
        tree, the folder overlaps another lease's, the tree holds unsaved work
        or a commit the ruling protects, git cannot answer),
        `argument_missing` (`discard_unsaved` without a reason), `lock_held`.

        **The order, and why it is safe against a stale close (N3).** The slow
        reads happen first: the path facts, the processes, the git ruling. Then
        one short `BEGIN IMMEDIATE` re-reads the lease row — still held, still
        this owner, still this folder — **renames** the tree into
        `<root>/.trash/<lease id>-<uuid>` and writes `note = "closing: <path>"`.
        A close that lost the race to a release and a fresh holder therefore
        refuses instead of deleting the new holder's tree, and the rename either
        happens or does not. Everything slow (the git registration, the delete)
        runs outside any transaction, and the lease is released in one short
        transaction at the end.

        **A kill is repeatable (N5).** Once the note marks the lease closing the
        checks have passed and are not run again: a repeat close finds the trash
        entry it recorded and finishes the delete and the release, without a
        discard. `sweep_trash` finishes an entry left by a kill with no lease.

        **The window that remains:** between the link check and the rename the
        transaction is open, so no other *harness* writer can move the folder,
        but a process outside the harness could still replace a component with a
        link; the link is checked once more inside the transaction.
        """
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                       ifc.ARGUMENT_MISSING)
        if discard_unsaved and not (isinstance(reason, str) and reason.strip()):
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.ARGUMENT_MISSING,
                "discarding unsaved work needs an explicit reason, which is "
                "recorded")
        row = self._row(lease_id)
        if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                       ifc.LEASE_NOT_HELD,
                                       "not a held lease of this owner")
        if row["kind"] != "worktree" or not row["tmp_dir"]:
            return self._finish_close(lease_id, owner_id, reason, None)
        root = self._root("close_worktree")
        key = _path_key(row["tmp_dir"], "close_worktree")
        root_key = _path_key(root, "close_worktree")
        already = self._trash_path_of(row["note"])
        if already is None:
            self._worktree_checks(row, key, root, root_key, "close_worktree")
            recorded = [ifc.ProcessIdentity(one["pid"], one["created_at"])
                        for one in self._conn.execute(
                            "SELECT pid, created_at FROM lease_processes "
                            "WHERE lease_id=?", (lease_id,)).fetchall()]
            self._refuse_living(recorded, (), "close_worktree")
            source = Path(row["tmp_dir"])
            moved = None
            if os.path.lexists(sweeper.extended_path(source)):
                unsaved = _unsaved(source, self._git_exe)
                if unsaved is not None:
                    kind, detail = unsaved
                    if kind == "git-unknown":
                        raise ifc.InterfaceRefused(
                            INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                            f"git cannot answer for {source}: {detail}; the "
                            f"tree is not deleted on an unknown")
                    if not discard_unsaved:
                        raise ifc.InterfaceRefused(
                            INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                            f"{source} holds {kind}: {detail}. The lead may "
                            f"discard it with an explicit reason")
                moved = self._move_aside(lease_id, owner_id, row, root, source)
            else:
                entries = self._trash_entries(root, lease_id)
                if entries:
                    moved = entries[0]
            if moved is not None:
                self._prune_registration(moved)
        else:
            moved = Path(already)
            if not os.path.lexists(sweeper.extended_path(moved)):
                entries = self._trash_entries(root, lease_id)
                moved = entries[0] if entries else None
        note = None
        if moved is not None and os.path.lexists(sweeper.extended_path(moved)):
            _make_writable(moved)
            sweeper.apply({"removed": [{"path": str(moved)}]})
            if os.path.lexists(sweeper.extended_path(moved)):
                note = (f"trash remainder at {moved}: sweep_trash removes it")
        return self._finish_close(lease_id, owner_id, reason, note,
                                  discarded=bool(discard_unsaved))

    def _move_aside(self, lease_id, owner_id, row, root, source):
        """The rename, inside the transaction that rechecks the lease (N3)."""
        trash = self._trash_root(root)
        try:
            os.makedirs(sweeper.extended_path(trash), exist_ok=True)
        except OSError as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                f"no trash folder under {root}: {exc}; nothing was moved"
            ) from None
        target = trash / ("%s-%s" % (lease_id, uuid.uuid4().hex))
        with self._writing("close_worktree") as conn:
            again = conn.execute("SELECT * FROM leases WHERE id=?",
                                 (lease_id,)).fetchone()
            if again is None or again["state"] != "held" \
                    or again["owner_id"] != owner_id \
                    or again["tmp_dir"] != row["tmp_dir"]:
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                    "the lease changed while the tree was checked; nothing was "
                    "moved")
            link = _first_link(root, source)
            if link is not None:
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                    f"{source if link == 'outside' else link} is a link at the "
                    f"moment of the move; nothing was moved")
            try:
                os.rename(sweeper.extended_path(source),
                          sweeper.extended_path(target))
            except OSError as exc:
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                    f"{source} could not be moved aside "
                    f"({type(exc).__name__}: {exc}); it is held open or on "
                    f"another volume, and nothing was changed") from None
            conn.execute("UPDATE leases SET note=? WHERE id=? AND state='held'",
                         (CLOSING + str(target), lease_id))
        return target

    def _prune_registration(self, tree):
        exe = self._git_exe or _git_exe()
        common, locked = _git_registration(exe, tree)
        if common is None:
            return
        if locked:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"the linked worktree's registration under {common} is locked; "
                f"it is not removed behind git's back")
        if exe is None:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"the tree is moved aside but git is not on PATH, so its "
                f"registration under {common} cannot be removed")
        answer = _git_run(exe, common.parent, "--git-dir", str(common),
                          "worktree", "prune")
        if answer is None or answer.returncode != 0:
            detail = (answer.stdout + answer.stderr).strip()[:200] if answer \
                else "git did not answer"
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"git worktree prune did not run: {detail}")

    def _finish_close(self, lease_id, owner_id, reason, note, discarded=False):
        now = self._now()
        if discarded and reason:
            reason = f"discarded unsaved work: {reason}"
        with self._writing("close_worktree") as conn:
            row = conn.execute("SELECT state, owner_id FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
                return self._lease(lease_id)
            cursor = conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=?, note=COALESCE(?, note) "
                "WHERE id=? AND state='held'", (now, owner_id,
                                                reason if reason is not None
                                                else "worktree closed",
                                                note, lease_id))
            if cursor.rowcount != 1:
                return self._lease(lease_id)
        return self._lease(lease_id)

    def sweep_trash(self):
        """Delete what a killed close left in `<root>/.trash` (SF1, for S7a).

        Every entry is finished the same way a repeat close finishes its own:
        a link or a folder no lease recorded is **left and reported**, never
        deleted; read-only files are cleared first. Returns one dict per entry.
        """
        root = self._root("sweep_trash")
        trash = self._trash_root(root)
        rows = self._conn.execute(
            "SELECT id, note FROM leases").fetchall()
        owned = {}
        for row in rows:
            path = self._trash_path_of(row["note"])
            if path:
                owned[os.path.normcase(path)] = row["id"]
        report = []
        for entry in sorted(trash.iterdir()) if trash.is_dir() else []:
            key = os.path.normcase(str(entry))
            outcome = {"path": str(entry), "action": "kept", "detail": ""}
            if sweeper.is_reparse_point(entry):
                outcome["detail"] = "a link in the trash is not followed"
            elif key not in owned:
                outcome["detail"] = ("no lease recorded this entry; it is not "
                                     "deleted")
            else:
                _make_writable(entry)
                sweeper.apply({"removed": [{"path": str(entry)}]})
                if os.path.lexists(sweeper.extended_path(entry)):
                    outcome["detail"] = "removed in part; run again"
                else:
                    outcome["action"] = "removed"
            report.append(outcome)
        return report

    # -- slots ------------------------------------------------------------
    def acquire_slot(self, lane, session_id, agent, ttl_seconds, lease_id=None):
        """One slot of the dynamic cap (GOV-6).

        `lease_held` (this session holds a slot), `argument_missing` (no lane or
        session; a `lease_id` that is not a held lease — should-fix 6),
        `lock_held`. The slot records the `session` lease it belongs to: the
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
                    "SELECT id FROM leases WHERE id=? AND state='held'",
                    (lease_id,)).fetchone()
                if row is None:
                    raise ifc.InterfaceRefused(
                        INTERFACE, "acquire_slot", ifc.ARGUMENT_MISSING,
                        f"{lease_id!r} is not a held lease; a slot links a "
                        f"held session lease")
                link = lease_id
            try:
                conn.execute(
                    "INSERT INTO slot_leases(id, lane, session_id, agent, "
                    "lease_id, taken_at, ends_at, state) VALUES(?, ?, ?, ?, ?, "
                    "?, ?, 'held')",
                    (slot_id, lane, session_id, agent, link, now,
                     self._ends_at(now, ttl, "acquire_slot") if ttl else None))
            except sqlite3.IntegrityError as exc:
                raise (self._conflict("acquire_slot", exc) or exc) from None
        return self._slot(slot_id)

    def _slot(self, slot_id):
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

    def reclaim_slot(self, slot_id, live=()):
        """Free an ended slot whose session is gone (GOV-6).

        `lease_not_held` (no such held slot), `lease_not_expired` (its end time
        has not passed; a slot without one is released, never reclaimed),
        `lease_child_alive` / `lease_child_unreadable` (the session lease it is
        linked to, or a supplied process, is alive or unreadable),
        `argument_missing` (no slot id; a slot with no session link and no
        process supplied — should-fix 9: no link, no evidence, no reclaim),
        `lock_held`.

        The linked lease's processes and their liveness are read first; inside
        one transaction the slot row, its end time and the linked process rows
        are read again and compared before the write.
        """
        if not slot_id:
            raise ifc.InterfaceRefused(INTERFACE, "reclaim_slot",
                                       ifc.ARGUMENT_MISSING)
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
            if not row["lease_id"] and not supplied:
                raise ifc.InterfaceRefused(
                    INTERFACE, "reclaim_slot", ifc.ARGUMENT_MISSING,
                    "this slot names no session lease and no process was "
                    "supplied: there is no evidence that its session is gone")
            observed = (self._recorded(self._conn, row["lease_id"])
                        if row["lease_id"] else [])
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
                        or (self._recorded(conn, again["lease_id"])
                            if again["lease_id"] else []) != observed:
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
    def overdue(self, now=None, grace_seconds=OVERDUE_GRACE_SECONDS):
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
