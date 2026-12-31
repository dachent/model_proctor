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
    skipped and named, never touched;
  * a link or junction is never followed: the entry is held and named;
  * an entry any held lease names, contains, or lies inside is held and named;
  * a worktree with uncommitted or unpushed work is held and named, and so is
    one whose git cannot be read;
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

import sweeper

#: The classes this module sweeps, in the sweeper's own list.
CLASSES = sweeper.SWEEPABLE_CLASSES

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: How much of a worktree entry is walked for repositories, and how many.
GIT_DEPTH = 3
GIT_LIMIT = 32

#: One move, as a seam: a test replaces it to stop the sweep in the middle.
MOVE = os.replace


def _norm(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def _within(child, root):
    child, root = _norm(child), _norm(root)
    return child == root or child.startswith(root.rstrip(os.sep) + os.sep)


def _stamp(now):
    return datetime.datetime.fromtimestamp(
        now, datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sidecar(entry):
    entry = Path(entry)
    return entry.parent / (entry.name + ".json")


def _live_leases(governor):
    """The held leases, as the store answers them; a store that fails raises."""
    return governor.leases().held()


def _held_rows(leases):
    return [one for one in leases if str(getattr(one, "state", "")) == "held"]


def _lease_paths(leases):
    """The folders the held leases name: their scopes and temp dirs."""
    out = []
    for one in leases:
        for value in (getattr(one, "scope", None), getattr(one, "tmp_dir", None)):
            if isinstance(value, str) and value and (
                    os.path.isabs(value) or os.sep in value or "/" in value):
                out.append(value)
    return out


def _leased(entry, leases):
    """Why a held lease keeps this entry, or None."""
    for scope in _lease_paths(leases):
        if _within(entry, scope) or _within(scope, entry):
            return "a held lease names %s" % (scope,)
    return None


def _repositories(entry):
    """The repository roots under one entry, bounded; None when past the bound."""
    found = []
    base_depth = len(Path(entry).parts)
    for base, dirs, files in os.walk(entry):
        depth = len(Path(base).parts) - base_depth
        if depth >= GIT_DEPTH:
            dirs[:] = []
        marker = os.path.join(base, ".git")
        if os.path.lexists(marker):
            found.append(base)
            dirs[:] = []
            if len(found) > GIT_LIMIT:
                return None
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

    Uncommitted or unpushed work is work someone would lose. A repository that
    cannot be read is not an empty one: it stays, named.
    """
    repos = _repositories(entry)
    if repos is None:
        return "too many repositories under it to read"
    for repo in repos:
        status = _git(["status", "--porcelain", "--untracked-files=normal"], repo)
        if status is None:
            return "the worktree's git cannot be read at %s" % (repo,)
        if status.strip():
            return "uncommitted work at %s" % (repo,)
        ahead = _git(["rev-list", "--count", "--branches", "--not", "--remotes"],
                     repo)
        if ahead is None:
            return "the worktree's unpushed commits cannot be read at %s" % (repo,)
        try:
            count = int(ahead.strip() or "0")
        except ValueError:
            return "the worktree's unpushed commits cannot be read at %s" % (repo,)
        if count:
            return "%d unpushed commit(s) at %s" % (count, repo)
    return None


def _move(entry, trash, kind, reason, now):
    """Move one entry into the trash, sidecar first; returns the trash path."""
    trash.mkdir(parents=True, exist_ok=True)
    target = trash / ("%s-%s-%s" % (kind, Path(entry).name, _stamp(now)))
    count = 1
    while os.path.lexists(sweeper.extended_path(target)):
        count += 1
        target = trash / ("%s-%s-%s-%d" % (kind, Path(entry).name,
                                           _stamp(now), count))
    side = _sidecar(target)
    side.write_text(json.dumps({"swept": kind, "at": _stamp(now),
                                "origin": str(entry), "reason": reason},
                               sort_keys=True), encoding="utf-8")
    try:
        MOVE(sweeper.extended_path(entry), sweeper.extended_path(target))
    except OSError:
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
    if os.path.dirname(_norm(wt_root)) != _norm(area):
        return None, [{"class": "wt", "root": str(wt_root), "state": "held",
                       "code": "trash_outside_the_state_area",
                       "detail": "the trash the sweeper deletes from is "
                                 "outside the area the governor was given"}]
    roots = []
    outside = []
    for name in CLASSES:
        root = Path(table[name])
        if os.path.dirname(_norm(root)) != _norm(area):
            outside.append({"class": name, "root": str(root),
                            "state": "outside_the_state_area"})
            continue
        roots.append((name, root))
    return (roots, wt_root), outside


def run(governor, *, now=None, keep_days=None):
    """Sweep the class roots this governor owns; never raises past a fault."""
    import paths
    now = time.time() if now is None else float(now)
    try:
        leases = _live_leases(governor)
    except Exception as exc:                  # noqa: BLE001 - held, never fine
        return {"state": "held",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "detail": "the lease store cannot be read: %s"
                          % (str(exc)[:200],),
                "moved": [], "kept": [], "named": [], "roots": []}
    leases = _held_rows(leases)
    table = paths.roots()
    planned, outside = _areas(governor, table)
    body = {"state": "swept", "moved": [], "kept": [], "named": [],
            "roots": [], "outside": outside, "trash": None}
    if planned is None:
        body["state"] = "held"
        body["named"].extend(list(outside))
        return body
    roots, wt_root = planned
    body["trash"] = str(Path(wt_root) / ".trash")
    for name, root in roots:
        row = {"class": name, "root": str(root), "state": "absent",
               "ttl_s": sweeper.CLASS_TTL_S.get(name)
               or sweeper.CLASS_TTL_S.get(name.rstrip("s")),
               "cap": sweeper.CLASS_CAPS.get(name)
               or sweeper.CLASS_CAPS.get(name.rstrip("s"))}
        body["roots"].append(row)
        if not root.is_dir():
            continue
        row["state"] = "swept"
        try:
            plan = sweeper.plan(root, ttl_s=row["ttl_s"], cap=row["cap"],
                                now=now, leases={})
        except Exception as exc:              # noqa: BLE001 - named, keeps going
            row["state"] = "held"
            row["code"] = getattr(exc, "code", None) or type(exc).__name__
            row["detail"] = str(exc)[:200]
            body["named"].append(dict(row))
            continue
        for item in plan.get("removed") or ():
            entry = Path(item["path"])
            why = None
            if item.get("reparse_point"):
                why = "a link or junction is never followed"
            elif _leased(entry, leases):
                why = _leased(entry, leases)
            elif name == "wt":
                why = _worktree_keeps(entry)
            if why is not None:
                body["kept"].append({"path": str(entry), "class": name,
                                     "action": "kept", "detail": why})
                continue
            # the lease store is read again just before the move: a lease
            # taken while this sweep ran keeps its entry
            try:
                again = _held_rows(_live_leases(governor))
            except Exception as exc:          # noqa: BLE001 - held, named
                body["state"] = "held"
                body["named"].append(
                    {"class": name, "path": str(entry), "state": "held",
                     "code": getattr(exc, "code", None) or type(exc).__name__,
                     "detail": "the lease store cannot be re-read"})
                body["kept"].append({"path": str(entry), "class": name,
                                     "action": "kept",
                                     "detail": "the lease store cannot be re-read"})
                continue
            if _leased(entry, again):
                body["kept"].append({"path": str(entry), "class": name,
                                     "action": "kept",
                                     "detail": _leased(entry, again)})
                continue
            try:
                target = _move(entry, Path(wt_root) / ".trash", name,
                               item.get("reason") or "ttl", now)
            except OSError as exc:
                row["state"] = "held"
                body["named"].append(
                    {"class": name, "path": str(entry), "state": "held",
                     "code": "move_refused",
                     "detail": "%s: %s" % (type(exc).__name__, str(exc)[:200])})
                continue
            body["moved"].append({"path": str(entry), "class": name,
                                  "action": "moved_to_trash",
                                  "reason": item.get("reason") or "ttl",
                                  "trash": str(target)})
    if body["named"] and body["state"] == "swept":
        body["state"] = "held"
    return body
