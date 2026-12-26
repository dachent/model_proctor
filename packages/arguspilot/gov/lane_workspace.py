#!/usr/bin/env python3
"""lane_workspace — one working folder and one branch per lane (plan 3.4, STO-1).

Today nothing makes a lane's working folder or its branch: a start binds a
session with no workspace and the assignment names the repository, so every lane
of one repository would work in the same checkout. This module is that one
maker, and it answers WIRE-B's `folder_of` first:

  * **the folder is the lane's**, under the worktree root `core/paths.py`
    resolves (`wt`), one per repository and lane; the branch is `step/<lane>`
    and its base the target's integration branch as the **code host** holds it
    (one read of the ref, the SHA recorded with the intent).
  * **intent before the act, read back after it.** The record (a
    `lane_worktree` event) is written before git runs and read back after: the
    folder exists, its HEAD is the base, its branch is the lane's. A second call
    after a kill finds the record and the folder and reuses them — never a
    second worktree, never a second branch.
  * **nothing dirty or foreign is cleaned.** A folder that is not a worktree of
    this repository, a branch that exists at another commit, a worktree with
    changes: each is a named refusal; the module deletes nothing.
  * **the lease is the one `complete_lane` looks for** (`worktree`, scope = the
    lane), taken in the ledger before the folder is made and counted against the
    disk/worktree class of the cap (GOV-6).
  * **the host confirms the folder.** A session is created with the folder as
    its workspace; a host that does not show that workspace back is a refusal,
    and the lease and the intent go back with it.
  * **release only what is pushed.** The folder goes when its work is on the
    remote branch at its HEAD and the working tree is clean; anything else stays,
    with the lease still held and the reason named.

Stdlib and git only, Python 3.10.
"""
import json
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "LaneWorkspace"
#: The ledger entity of one lane's folder.
ENTITY = "lane_worktree"
WORKTREE_KIND = "worktree"
BRANCH_PREFIX = "step/"
GIT_TIMEOUT_S = 300


class WorkspaceRefused(RuntimeError):
    """A folder, a branch or a lease this module will not make or take back."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


# -- the names ---------------------------------------------------------------
def _lane(value):
    lane = str(value or "").strip()
    if not lane:
        raise WorkspaceRefused("lane", ifc.ARGUMENT_MISSING, "no lane")
    if lane != lane.strip("/") or ".." in lane.split("/") or "\\\\" in lane:
        raise WorkspaceRefused("lane", ifc.REQUEST_INVALID,
                               "%r is not a lane name" % (lane,))
    return lane


def _slug(text):
    return "-".join(part for part in str(text or "").replace("\\\\", "/")
                    .split("/") if part) or "lane"


def _repo_of(governor):
    repo = getattr(governor, "repo", None)
    if not isinstance(repo, str) or not repo.strip():
        target = (getattr(governor, "targets", None) or ())
        first = target[0] if target else {}
        repo = (first or {}).get("repo") if isinstance(first, dict) else None
    return str(repo or "").strip("/") or "repo"


def _root(governor):
    """The one worktree root, from `core/paths.py` (STO-1), never guessed."""
    import paths
    root = paths.get("wt")
    return os.path.abspath(str(root))


def folder_path(governor, lane):
    """Where this lane's folder lives: the worktree root, the repo, the lane."""
    return os.path.join(_root(governor), _slug(_repo_of(governor)),
                        _slug(_lane(lane)))


def branch_of(lane):
    """The lane's branch, one spelling (`step/<lane>`)."""
    return BRANCH_PREFIX + _lane(lane)


# -- the record --------------------------------------------------------------
def _conn(governor):
    store = getattr(governor, "store", None)
    if store is None:
        return None
    try:
        return store().connection()
    except Exception:                          # noqa: BLE001 - no store, no row
        return None


def recorded(governor, lane):
    """The newest `lane_worktree` row for this lane, or None."""
    conn = _conn(governor)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq DESC LIMIT 1", (ENTITY, _lane(lane))).fetchone()
    except Exception:                          # noqa: BLE001 - unreadable, none
        return None
    if row is None:
        return None
    try:
        body = json.loads(row[0] or "{}")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def folder_of(governor, lane):
    """The lane's folder, branch and base — read, never made (WIRE-B's call).

    Before the first start the answer is the folder the start *would* take and
    the branch it would carry, with `base_sha` empty; after it, the base the
    code host held when the folder was made.
    """
    lane_name = _lane(lane)
    row = recorded(governor, lane_name) or {}
    return {"path": str(row.get("path") or folder_path(governor, lane_name)),
            "branch": str(row.get("branch") or branch_of(lane_name)),
            "base_sha": str(row.get("base_sha") or "")}


def git(args, cwd, *, timeout=GIT_TIMEOUT_S):
    """One git call, its answer or a named refusal (never a traceback)."""
    try:
        run = subprocess.run(["git"] + list(args), cwd=str(cwd),
                             capture_output=True, timeout=timeout, text=True,
                             encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise WorkspaceRefused("git", ifc.ADAPTER_REFUSED,
                               "git is not on this machine's PATH") from None
    except subprocess.TimeoutExpired:
        raise WorkspaceRefused("git", ifc.ADAPTER_UNKNOWN,
                               "git did not answer within %ds" % timeout
                               ) from None
    return run
