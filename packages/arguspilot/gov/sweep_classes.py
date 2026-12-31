#!/usr/bin/env python3
"""sweep_classes — the class sweep the tick runs (STO-1, plan 3.4).

`sweeper.sweep` is the one cleanup path for the ephemeral classes, and until
S4-O10 no shipped caller ran it: the tick swept `.trash` only, so expired and
over-cap entries in `wt/`, `cache/`, `sessions/` and `sandbox/` stayed for ever.

This module is the caller. It decides nothing the sweeper does not: the plan
comes from `sweeper.plan` (TTL from plan 3.4, caps from 3.4, no lease-driven
removal), and the removal is the sweeper's own `.trash` route — an entry is
**moved** into the worktree root's `.trash` with a sidecar, and
`LeaseStore.sweep_trash` deletes it after its limit. The refusals are this
module's, because a sweep is the one operation that cannot be undone:

  * only the class roots that sit in the same area as the governor's own state
    root are swept; a root declared elsewhere (the environment can name one) is
    skipped and named, never touched, and `sweeper.assert_sweepable` is asked
    before every class root;
  * a link or junction is never followed: it is held and named, at the plan and
    again at the move;
  * an entry any held lease names, contains, or lies inside is held and named;
    a lease names its class and scope, so a session lease keeps its
    `sessions/<sid>` folder;
  * a worktree with a repository anywhere under it is held while that
    repository has uncommitted or untracked work, or commits no remote holds
    (`rev-list HEAD --all --not --remotes`, which covers a stash and a detached
    HEAD); an unreadable tree, one past the time limit, or one whose git cannot
    be read is held and named;
  * the lease read and the move share the lease store's write lock
    (`LeaseStore.move_unleased`, the same shape as `close_worktree`), so a lease
    taken while the sweep runs keeps its entry;
  * the sidecar carries the store's own time format, so `sweep_trash` can read
    the moment the entry left its root;
  * a lease store that cannot be read stops the sweep: held and named, never
    "fine".

Python 3.10, stdlib only.
"""
import datetime
import json
import os
import subprocess
import time
from pathlib import Path

import interfaces as ifc
import lease_store
import sweeper
import upkeep

#: The classes this module sweeps, in the sweeper's own list.
CLASSES = sweeper.SWEEPABLE_CLASSES

#: The store's one time format (UTC with `Z`); a sidecar is read by the store.
TIME_FORMAT = lease_store.TIME_FORMAT

#: How many repositories one worktree entry may hold before it is held unread.
GIT_LIMIT = 64

#: How long the git reading of one worktree entry may take before it is held.
GIT_WALK_S = 120

#: One move, as a seam: a test replaces it to stop the sweep in the middle.
MOVE = os.replace


def _norm(path):
    """One spelling of a path: the sweeper's own key (extended prefix, 8.3, case)."""
    return sweeper.path_key(path)


def _same(one, two):
    """True when both names are one path; `samefile` where both exist (D-7)."""
    try:
        return os.path.samefile(one, two)
    except OSError:
        return _norm(one) == _norm(two)


def _within(child, root):
    if _same(child, root):
        return True
    child, root = _norm(child), _norm(root)
    return child.startswith(root.rstrip(os.sep) + os.sep)


def _epoch(stamp):
    """A stored time as seconds, or None when it is not the store's format."""
    try:
        return datetime.datetime.strptime(
            str(stamp), TIME_FORMAT).replace(
                tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _stamp(now):
    """The moment in the store's own format, for the sidecar the store reads."""
    return datetime.datetime.fromtimestamp(
        now, datetime.timezone.utc).strftime(TIME_FORMAT)


def _name_stamp(now):
    """The same moment as a file name (a Windows name holds no colon)."""
    return _stamp(now).replace(":", "-")


def _sidecar(entry):
    entry = Path(entry)
    return entry.parent / (entry.name + ".json")


def _live_leases(governor):
    """The held leases, as the store answers them; a store that fails raises."""
    return governor.leases().held()


def _held_rows(leases):
    return [one for one in leases if str(getattr(one, "state", "")) == "held"]


def _lease_paths(leases):
    """The folders the held leases name, by class and scope (session ids too)."""
    out = []
    for one in leases:
        out.extend(lease_store.lease_folders(
            getattr(one, "kind", None), getattr(one, "scope", None),
            getattr(one, "tmp_dir", None)))
    return out


def _leased(entry, leases):
    """Why a held lease keeps this entry, or None."""
    for scope in _lease_paths(leases):
        if _within(entry, scope) or _within(scope, entry):
            return "a held lease names %s" % (scope,)
    return None


def _session_rows(governor):
    """The sessions table as the sweep reads it: sid -> state and lease id."""
    conn = governor.store().connection()
    return {row["sid"]: {"state": row["state"], "lease_id": row["lease_id"]}
            for row in conn.execute(
                "SELECT sid, state, lease_id FROM sessions").fetchall()
            if row["sid"]}


def _session_keeps(entry, sessions, held_ids):
    """Why the sessions row of this folder keeps it, or None (S4-O32 Q-1).

    The folder is `<sid>`, and the sessions table is what says whether that
    session is over: not an ended state, or the session's own lease still held.
    The lease is looked up by the row's `lease_id`, never by the spelling of a
    lease's scope -- the shipped start's session lease names `<lane>/<hex>`, not
    the sid, and it still holds the session it was taken for.
    """
    name = Path(entry).name
    row = sessions.get(name)
    if row is None:
        return None
    state = str(row.get("state") or "")
    if state not in upkeep.ENDED:
        return "session %s is not ended (%s)" % (name, state or "no state")
    lease_id = row.get("lease_id")
    if lease_id and str(lease_id) in held_ids:
        return "a lease of session %s is held (%s)" % (name, lease_id)
    return None


class _SweepSlow(Exception):
    """The walk or the git reading of one entry passed its time limit."""


class _TooMany(Exception):
    """One entry holds more repositories than the sweep will read."""


def _is_bare(items):
    """True when a folder's own entries have the shape of a bare repository."""
    named = {item.name.lower(): item for item in items}
    head, objects, refs = named.get("head"), named.get("objects"), named.get("refs")
    try:
        return (head is not None and head.is_file(follow_symlinks=False)
                and objects is not None
                and objects.is_dir(follow_symlinks=False)
                and refs is not None and refs.is_dir(follow_symlinks=False))
    except OSError:
        return False


def _repositories(entry, deadline):
    """Every repository root under one entry, at any depth.

    A `.git` file or folder is a repository; a bare shape is one too. `.git`
    folders and links are not walked: the tree is the entry, and a junction
    below it points at something that is not this tree. An unreadable folder
    is not an empty one (`_SweepSlow`), and neither a bound on the count nor
    the deadline may read as "clean": both stop the whole check.
    """
    found = []
    stack = [str(entry)]
    while stack:
        if time.monotonic() >= deadline:
            raise _SweepSlow()
        base = stack.pop()
        try:
            with os.scandir(sweeper.extended_path(base)) as listed:
                items = list(listed)
        except OSError:
            raise _SweepSlow() from None
        if any(item.name.lower() == ".git" for item in items) \
                or _is_bare(items):
            found.append(base)
            if len(found) >= GIT_LIMIT:
                raise _TooMany()
        for item in items:
            if item.name.lower() == ".git":
                continue
            if sweeper.is_reparse_point(item.path):
                continue
            try:
                if item.is_dir(follow_symlinks=False):
                    stack.append(item.path)
            except OSError:
                raise _SweepSlow() from None
    return found


def _git(argv, folder):
    """`git`'s answer, or None when it cannot be read at all."""
    try:
        done = subprocess.run(["git", "-C", str(folder)] + list(argv),
                              capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout


def _worktree_keeps(entry):
    """Why a worktree entry must stay, or None when it holds no work.

    Any repository at any depth counts. Uncommitted or untracked work is work
    someone would lose; so is a commit no remote holds, and `HEAD` is named
    apart from `--all` so a detached commit and a stash both count. A
    repository that cannot be read, a tree past the time limit, and a tree with
    more repositories than the bound are all "not empty": they stay, named.
    """
    deadline = time.monotonic() + GIT_WALK_S
    try:
        repos = _repositories(entry, deadline)
    except _SweepSlow:
        return "the worktree's git cannot be read within %ds" % (GIT_WALK_S,)
    except _TooMany:
        return "more than %d repositories under it; not read" % (GIT_LIMIT,)
    for repo in repos:
        if time.monotonic() >= deadline:
            return "the worktree's git cannot be read within %ds" % (GIT_WALK_S,)
        status = _git(["status", "--porcelain", "--untracked-files=normal"], repo)
        if status is None:
            return "the worktree's git cannot be read at %s" % (repo,)
        if status.strip():
            return "uncommitted work at %s" % (repo,)
        if time.monotonic() >= deadline:
            return "the worktree's git cannot be read within %ds" % (GIT_WALK_S,)
        ahead = _git(["rev-list", "HEAD", "--all", "--not", "--remotes"], repo)
        if ahead is None:
            return "the worktree's unpushed commits cannot be read at %s" % (repo,)
        if time.monotonic() >= deadline:
            return "the worktree's git cannot be read within %ds" % (GIT_WALK_S,)
        if ahead.strip():
            return "%d unpushed commit(s) at %s" % (len(ahead.splitlines()), repo)
    return None


def _lease_end(lease):
    """A held lease's end as seconds; an unreadable one never looks expired."""
    moment = _epoch(getattr(lease, "ends_at", None))
    return float("inf") if moment is None else moment


def _plan_leases(leases, root):
    """The held leases as `sweeper.plan` reads them: entry name -> end time."""
    named = {}
    for one in leases:
        for folder in lease_store.lease_folders(
                getattr(one, "kind", None), getattr(one, "scope", None),
                getattr(one, "tmp_dir", None)):
            if _same(os.path.dirname(str(folder)), root):
                name = Path(folder).name
                named[name] = _lease_end(one)
                named.setdefault(os.path.normcase(name), named[name])
    return named


def _move(entry, trash, kind, reason, now, governor):
    """Move one entry into the trash, sidecar first; returns the trash path."""
    trash.mkdir(parents=True, exist_ok=True)
    target = trash / ("%s-%s-%s" % (kind, Path(entry).name, _name_stamp(now)))
    count = 1
    while os.path.lexists(sweeper.extended_path(target)):
        count += 1
        target = trash / ("%s-%s-%s-%d" % (kind, Path(entry).name,
                                           _name_stamp(now), count))
    side = _sidecar(target)
    side.write_text(json.dumps({"swept": kind, "at": _stamp(now),
                                "origin": str(entry), "reason": reason},
                               sort_keys=True), encoding="utf-8")
    try:
        governor.leases().move_unleased(
            sweeper.extended_path(entry), sweeper.extended_path(target),
            move=MOVE)
    except BaseException:
        try:
            os.remove(sweeper.extended_path(side))
        except OSError:
            pass
        raise
    return target


def _areas(governor, table):
    """The class roots this governor may sweep, and the ones it may not."""
    area = Path(os.path.abspath(str(governor.state))).parent
    wt_root = Path(table["wt"])
    if not _same(os.path.dirname(str(wt_root)), area):
        return None, [{"class": "wt", "root": str(wt_root), "state": "held",
                       "code": "trash_outside_the_state_area",
                       "detail": "the trash the sweeper deletes from is "
                                 "outside the area the governor was given"}]
    roots = []
    outside = []
    for name in CLASSES:
        root = Path(table[name])
        if not _same(os.path.dirname(str(root)), area):
            outside.append({"class": name, "root": str(root),
                            "state": "outside_the_state_area"})
            continue
        roots.append((name, root))
    return (roots, wt_root), outside


def _declared(governor):
    """The environment `paths` reads, with the governor's own roots declared.

    A class root pointed at the governor's state, custody, spool or release
    folder is refused even when the environment names no such root: the config
    is a declaration too, and `assert_sweepable` compares both with the one
    path key (S4-O32 Q-3).
    """
    environ = dict(os.environ)
    own = (("state", getattr(governor, "state", None)),
           ("custody", getattr(governor, "custody", None)),
           ("gov", getattr(governor, "gov", None)),
           ("spool", getattr(governor, "spool", None)),
           ("sessions", getattr(governor, "sessions_root", None)))
    for key, value in own:
        if value:
            environ["BVH_PATH_" + key.upper()] = str(value)
    return environ


def run(governor, *, now=None, keep_days=None):
    """Sweep the class roots this governor owns; never raises past a fault."""
    import paths
    if now is None:
        try:
            now = _epoch(governor.now())
        except Exception as exc:              # noqa: BLE001 - held, never fine
            return {"state": "held", "code": getattr(exc, "code", None)
                    or type(exc).__name__,
                    "detail": "the governor's clock cannot be read",
                    "moved": [], "kept": [], "named": [], "roots": []}
        if now is None:
            return {"state": "held", "code": "clock_unreadable",
                    "detail": "the governor's clock cannot be read",
                    "moved": [], "kept": [], "named": [], "roots": []}
    else:
        now = float(now)
    try:
        leases = _held_rows(_live_leases(governor))
    except Exception as exc:                  # noqa: BLE001 - held, never fine
        return {"state": "held",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "detail": "the lease store cannot be read: %s"
                          % (str(exc)[:200],),
                "moved": [], "kept": [], "named": [], "roots": []}
    try:
        sessions = _session_rows(governor)
    except Exception as exc:                  # noqa: BLE001 - held, never fine
        return {"state": "held",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "detail": "the sessions table cannot be read: %s"
                          % (str(exc)[:200],),
                "moved": [], "kept": [], "named": [], "roots": []}
    held_ids = {str(one.lease_id) for one in leases}
    environ = _declared(governor)
    table = paths.roots(environ)
    planned, outside = _areas(governor, table)
    body = {"state": "swept", "moved": [], "kept": [], "named": [],
            "roots": [], "outside": outside, "trash": None}
    if planned is None:
        body["state"] = "held"
        body["named"].extend(list(outside))
        return body
    roots, wt_root = planned
    body["trash"] = str(Path(wt_root) / ".trash")
    try:
        sweeper.assert_sweepable(wt_root, environ)
    except sweeper.SweepRefused as exc:
        body["state"] = "held"
        body["named"].append(
            {"class": "wt", "root": str(wt_root), "state": "held",
             "code": exc.reason,
             "detail": "the trash root is not a root a sweep may touch"})
        return body
    for name, root in roots:
        row = {"class": name, "root": str(root), "state": "absent",
               "ttl_s": sweeper.CLASS_TTL_S.get(name)
               or sweeper.CLASS_TTL_S.get(name.rstrip("s")),
               "cap": sweeper.CLASS_CAPS.get(name)
               or sweeper.CLASS_CAPS.get(name.rstrip("s"))}
        body["roots"].append(row)
        row["state"] = "swept"
        try:
            sweeper.assert_sweepable(root, environ)
        except sweeper.SweepRefused as exc:
            row["state"] = "held"
            row["code"] = exc.reason
            row["detail"] = "the class root is not a root a sweep may touch"
            body["named"].append(dict(row))
            continue
        except Exception as exc:              # noqa: BLE001 - named, keeps going
            row["state"] = "held"
            row["code"] = getattr(exc, "code", None) or type(exc).__name__
            row["detail"] = str(exc)[:200]
            body["named"].append(dict(row))
            continue
        if not root.is_dir():
            row["state"] = "absent"
            continue
        try:
            plan = sweeper.plan(root, ttl_s=row["ttl_s"], cap=row["cap"],
                                now=now, leases=_plan_leases(leases, root))
        except Exception as exc:              # noqa: BLE001 - named, keeps going
            row["state"] = "held"
            row["code"] = getattr(exc, "code", None) or type(exc).__name__
            row["detail"] = str(exc)[:200]
            body["named"].append(dict(row))
            continue
        for held_name in plan.get("kept") or ():
            held_entry = root / str(held_name)
            why = _leased(held_entry, leases)
            if why is not None:
                body["kept"].append({"path": str(held_entry), "class": name,
                                     "action": "kept", "detail": why})
        for item in plan.get("removed") or ():
            entry = Path(item["path"])
            why = None
            if item.get("reparse_point"):
                why = "a link or junction is never followed"
            elif _leased(entry, leases):
                why = _leased(entry, leases)
            elif name == "sessions":
                why = _session_keeps(entry, sessions, held_ids)
            elif name == "wt":
                why = _worktree_keeps(entry)
            if why is not None:
                body["kept"].append({"path": str(entry), "class": name,
                                     "action": "kept", "detail": why})
                continue
            # the lease read and the move are one step in the store: a lease
            # taken while this sweep ran keeps its entry (D-5), and the link
            # and identity checks run again inside that lock (D-6)
            try:
                target = _move(entry, Path(wt_root) / ".trash", name,
                               item.get("reason") or "ttl", now, governor)
            except ifc.InterfaceRefused as exc:
                detail = "%s: %s" % (exc.code, exc.detail)
                body["kept"].append({"path": str(entry), "class": name,
                                     "action": "kept", "detail": detail})
                if exc.code in (ifc.LOCK_HELD, ifc.LEASE_INVALID):
                    body["named"].append(
                        {"class": name, "path": str(entry), "state": "held",
                         "code": exc.code, "detail": detail})
                continue
            except Exception as exc:          # noqa: BLE001 - held, named
                row["state"] = "held"
                body["named"].append(
                    {"class": name, "path": str(entry), "state": "held",
                     "code": getattr(exc, "code", None) or type(exc).__name__,
                     "detail": "%s: %s" % (type(exc).__name__,
                                           str(exc)[:200])})
                continue
            body["moved"].append({"path": str(entry), "class": name,
                                  "action": "moved_to_trash",
                                  "reason": item.get("reason") or "ttl",
                                  "trash": str(target)})
    if body["named"] and body["state"] == "swept":
        body["state"] = "held"
    return body
