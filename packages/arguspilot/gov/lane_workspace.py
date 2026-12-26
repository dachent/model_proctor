#!/usr/bin/env python3
"""lane_workspace — one working folder and one branch per lane (plan 3.4, STO-1).

Today nothing makes a lane's working folder or its branch: a start binds a
session with no workspace and the assignment names the repository, so every lane
of one repository would work in the same checkout. This module is that one
maker, and it answers WIRE-B's `folder_of` first:

  * **the folder is the lane's**, under the worktree root `core/paths.py`
    resolves (`wt`), one per repository and lane; the branch is `step/<lane>`
    and its base the target's integration branch as the **code host** holds it
    (one read of the ref, the SHA recorded with the intent). The folder is cut
    from the local clone the governor's config names (`repo_checkout`): a start
    without one is not placed, and says so.
  * **intent before the act, read back after it.** The record (a
    `lane_worktree` event) is written before git runs and read back after: the
    folder exists, its HEAD is the base, its branch is the lane's. A second call
    after a kill finds the record, the lease and the folder and reuses them —
    never a second worktree, never a second branch.
  * **nothing dirty or foreign is cleaned.** A folder that is not a worktree of
    this lane, a branch that exists at another commit, a worktree with changes:
    each is a named refusal; the module deletes nothing.
  * **the lease is the one `complete_lane` looks for** (`worktree`, scope = the
    lane), taken in the ledger before the folder is made, and counted against
    the `wt` class cap (plan 3.4; a missing reading is a refusal, never a pass).
  * **the host confirms the folder.** A session is created with the folder as
    its workspace; a host that does not show that workspace back is a refusal,
    and `abandon` gives an empty folder back — a folder with work is never
    deleted.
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
#: How long a lane's folder is held before its lease may be reclaimed.
WORKTREE_TTL_S = 24 * 3600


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
    if lane != lane.strip("/") or ".." in lane.split("/") or "\\" in lane:
        raise WorkspaceRefused("lane", ifc.REQUEST_INVALID,
                               "%r is not a lane name" % (lane,))
    return lane


def _slug(text):
    parts = [part for part in str(text or "").replace("\\", "/").split("/")
             if part]
    return "-".join(parts) or "lane"


def _repo_of(governor):
    repo = getattr(governor, "repo", None)
    if not isinstance(repo, str) or not repo.strip():
        targets = getattr(governor, "targets", None) or ()
        first = targets[0] if targets else {}
        repo = (first or {}).get("repo") if isinstance(first, dict) else None
    return str(repo or "").strip("/") or "repo"


def _root(governor):
    """The one worktree root, from `core/paths.py` (STO-1), never guessed."""
    import paths
    return os.path.abspath(str(paths.get("wt")))


def folder_path(governor, lane):
    """Where this lane's folder lives: the worktree root, the repo, the lane."""
    return os.path.join(_root(governor), _slug(_repo_of(governor)),
                        _slug(_lane(lane)))


def branch_of(lane):
    """The lane's branch, one spelling (`step/<lane>`)."""
    return BRANCH_PREFIX + _lane(lane)


def _owner(lane):
    """The one owner string of the lease, spelled as dispatch spells it (W4)."""
    return "governor/%s" % str(lane).strip("/")


def _config(governor):
    body = getattr(governor, "config", None)
    return body if isinstance(body, dict) else {}


def checkout(governor, clone=None):
    """The local clone the worktree is cut from, or None (never guessed).

    `clone` is the caller's literal read of the one config key (the governor's
    own scanner wants the key read where it is dispatched); absent, the same
    key is read here.
    """
    if clone is None:
        clone = _config(governor).get("repo_checkout")
    if isinstance(clone, str) and os.path.isdir(clone):
        return os.path.abspath(clone)
    return None


def placed(governor, clone=None):
    """Is this governor configured to place lanes? (the start reads this once)"""
    return checkout(governor, clone=clone) is not None


def _stores(governor):
    """(the ledger, the lease store) — both are methods on the governor."""
    store = getattr(governor, "store", None)
    leases = getattr(governor, "leases", None)
    return (store() if callable(store) else store,
            leases() if callable(leases) else leases)


# -- the record --------------------------------------------------------------
def recorded(governor, lane):
    """The newest `lane_worktree` row for this lane, or None."""
    store, _leases = _stores(governor)
    if store is None:
        return None
    try:
        conn = store.connection()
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


def git(args, cwd):
    """One git call, its answer or a named refusal (never a traceback)."""
    try:
        return subprocess.run(["git"] + list(args), cwd=str(cwd),
                              capture_output=True, timeout=GIT_TIMEOUT_S,
                              text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise WorkspaceRefused("git", ifc.ADAPTER_REFUSED,
                               "git is not on this machine's PATH") from None
    except subprocess.TimeoutExpired:
        raise WorkspaceRefused("git", ifc.ADAPTER_UNKNOWN,
                               "git did not answer within %ds" % GIT_TIMEOUT_S
                               ) from None


def _event(governor, lane, at, body):
    """The record, written once per state: the newest row is the state."""
    import clock
    store, _leases = _stores(governor)
    if store is None:
        raise WorkspaceRefused("event", ifc.ADAPTER_UNKNOWN,
                               "no store, so no intent can be recorded")
    conn = store.connection()
    revision = store.current_revision(conn, ENTITY, lane)
    return store.append(conn, ifc.Event(
        event_id="%s:%s:%d" % (ENTITY, lane, revision + 1), kind="decision",
        entity_type=ENTITY, entity_id=lane, at=clock.now(at), payload=body),
        revision)


def _exists(path):
    return os.path.isdir(path)


def _is_worktree(path, branch, sha):
    """Is this folder a worktree of this lane, at its branch and on its base?

    The base must be an **ancestor** of HEAD, not HEAD itself: a lane that
    committed work before its session was lost starts again on what it made,
    and uncommitted work stays where it is (the start's record names it).
    """
    head = git(["rev-parse", "--abbrev-ref", "HEAD"], path)
    now = git(["rev-parse", "HEAD"], path)
    if head.returncode != 0 or now.returncode != 0:
        return False, "its HEAD cannot be read (%s)" % (
            (head.stderr or now.stderr or "").strip()[-160:] or "no answer")
    if branch and head.stdout.strip() != branch:
        return False, "it is on %r, not %r" % (head.stdout.strip(), branch)
    if not sha:
        return False, "the record names no base to stand on"
    if now.stdout.strip() != sha:
        run = git(["merge-base", "--is-ancestor", sha, now.stdout.strip()],
                  path)
        if run.returncode != 0:
            return False, "its HEAD is %s and the base %s is not an ancestor " \
                "of it" % (now.stdout.strip()[:12], sha[:12])
    return True, ""


def _dirty(path):
    run = git(["status", "--porcelain"], path)
    if run.returncode != 0:
        return "its status cannot be read"
    text = (run.stdout or "").strip()
    return text[:200] if text else ""


def _held_lease(leases, lane):
    """The lane's held `worktree` lease, if one is already in the ledger."""
    if leases is None:
        return None
    try:
        for one in leases.held():
            if str(getattr(one, "kind", "")) == WORKTREE_KIND and str(
                    getattr(one, "scope", "")).strip("/").casefold() == \
                    lane.casefold():
                return one
    except Exception:                          # noqa: BLE001 - named by caller
        return None
    return None


def _cap_check(governor):
    """Count one more lease against the `wt` class cap (plan 3.4, R11)."""
    import quota
    meter = getattr(governor, "meter", None)
    meter = meter() if callable(meter) else meter
    if meter is None:
        return {"state": "not_configured"}
    try:
        reading = meter.reading()
    except ifc.InterfaceRefused as exc:
        raise WorkspaceRefused("cap", exc.code, exc.detail) from None
    used = reading.get("wt_bytes") if isinstance(reading, dict) else None
    if used is None:
        raise WorkspaceRefused(
            "cap", ifc.ADAPTER_UNKNOWN,
            "the `wt` class has no reading, so one more lease cannot be "
            "counted against its cap")
    try:
        quota.lease_allowed("wt", used, quota.WORKTREE_LEASE_BYTES,
                            caps=_config(governor).get("caps"))
    except quota.QuotaRefused as exc:
        raise WorkspaceRefused("cap", ifc.POLICY_REFUSED, str(exc)) from None
    return {"state": "within", "used": used,
            "lease_bytes": quota.WORKTREE_LEASE_BYTES}


def _branch_sha(clone, branch):
    """The local branch's commit, or None when the branch is not there."""
    run = git(["rev-parse", "--verify", "--quiet", "refs/heads/%s" % branch],
              clone)
    sha = (run.stdout or "").strip()
    return sha if run.returncode == 0 and len(sha) == 40 else None


def _merge_base(clone, left, right):
    """The fork point of two commits in this clone, or None."""
    run = git(["merge-base", left, right], clone)
    sha = (run.stdout or "").strip()
    return sha if run.returncode == 0 and len(sha) == 40 else None


def _host_head(host, ref):
    """The host's commit for a ref, or None when it names none (a read only)."""
    try:
        return host.read_head(ref)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.ADAPTER_UNKNOWN:
            return None
        raise WorkspaceRefused("prepare", exc.code,
                               "the branch %r cannot be read back: %s"
                               % (ref, exc.detail or exc.code)) from None


def prepare(governor, target, lease_id, at=None, clone=None):
    """One worktree for the lane: the cap, the lease, the record, the folder.

    A second call after a kill finds the record, the lease and the folder and
    reuses them. A lane that committed before its session was lost reuses its
    folder too (its base is an ancestor of HEAD), and its uncommitted work is
    named in the answer. A branch that survives a release is attached at the
    remote's head, never recreated. Nothing is cleaned: a folder that is not this
    lane's worktree, a branch at another commit, a worktree with changes -- each
    is refused by name.
    """
    import clock
    lane = _lane(target.lane)
    branch = branch_of(lane)
    path = folder_path(governor, lane)
    _store, leases = _stores(governor)
    row = recorded(governor, lane) or {}
    base = str(row.get("base_sha") or "")
    held = _held_lease(leases, lane)
    if _exists(path):
        if not row:
            raise WorkspaceRefused(
                "prepare", ifc.HEAD_MOVED,
                "%s stands and this lane has no record of it: a folder nobody "
                "here made is not reused" % (path,))
        ok, why = _is_worktree(path, branch, base)
        if not ok:
            raise WorkspaceRefused(
                "prepare", ifc.HEAD_MOVED,
                "%s stands but is not this lane's worktree: %s" % (path, why))
        dirty = _dirty(path)
        if held is None:
            # a folder a completed lane kept (its work was not provably on the
            # remote) has no lease: the lane takes it back for this start
            _cap_check(governor)
            try:
                lease = leases.acquire(WORKTREE_KIND, lane, _owner(lane),
                                       processes=(ifc.ProcessIdentity.current(),),
                                       ttl_seconds=WORKTREE_TTL_S, tmp_dir=path)
            except ifc.InterfaceRefused as exc:
                raise WorkspaceRefused("prepare", exc.code, exc.detail) from None
            lease_id = lease.lease_id
        else:
            lease_id = held.lease_id
        body = dict(row, state="reused", dirty=dirty, lease_id=lease_id,
                    at=clock.now(at))
        _event(governor, lane, at, body)
        return {"state": "reused", "path": path, "branch": branch,
                "base_sha": base, "dirty": dirty, "lease_id": lease_id}
    clone = clone or checkout(governor)
    if not clone:
        raise WorkspaceRefused(
            "prepare", ifc.ARGUMENT_MISSING,
            "no local clone to cut the worktree from: name `repo_checkout` in "
            "the governor's config")
    base_ref = str(getattr(target, "base_ref", "") or "")
    if not base_ref.strip():
        raise WorkspaceRefused("prepare", ifc.ARGUMENT_MISSING,
                               "the target names no base_ref")
    host = getattr(governor, "code_host", None)
    if host is None:
        raise WorkspaceRefused("prepare", ifc.ADAPTER_UNKNOWN,
                               "no code host, so the base ref cannot be read")
    cap = _cap_check(governor)
    try:
        base = host.read_head(base_ref)
    except ifc.InterfaceRefused as exc:
        raise WorkspaceRefused(
            "prepare", exc.code,
            "the base ref %r cannot be read from the code host: %s"
            % (base_ref, exc.detail or exc.code)) from None
    if not isinstance(base, str) or len(base) != 40:
        raise WorkspaceRefused("prepare", ifc.ADAPTER_UNKNOWN,
                               "the host answers no commit for %r" % (base_ref,))
    fetched = git(["fetch", "--quiet", "origin", base_ref], clone)
    if fetched.returncode != 0:
        raise WorkspaceRefused(
            "prepare", ifc.ADAPTER_UNKNOWN,
            "the fetch of %r failed (%s)"
            % (base_ref, (fetched.stderr or "").strip()[-200:]))
    # a branch that survived a release (or a kill between the branch and the
    # folder) is attached, never made a second time; the decision is taken
    # before the lease so a refusal leaves nothing behind
    local = _branch_sha(clone, branch)
    attach = False
    if local is not None:
        remote = _host_head(host, branch)
        if remote is not None and local == remote:
            attach = True
            base = _merge_base(clone, base, local) or local
        elif remote is None and local == base:
            attach = True              # the kill left our own fresh branch
        else:
            raise WorkspaceRefused(
                "prepare", ifc.HEAD_MOVED,
                "the branch %r stands at %s (remote %s, base %s): it is ahead "
                "of or away from the remote, so no folder is put on it"
                % (branch, local[:12], (remote or "none")[:12], base[:12]))
    cap = _cap_check(governor)
    owner = _owner(lane)
    if held is not None:
        lease_id = held.lease_id
    else:
        try:
            lease = leases.acquire(WORKTREE_KIND, lane, owner,
                                   processes=(ifc.ProcessIdentity.current(),),
                                   ttl_seconds=WORKTREE_TTL_S, tmp_dir=path)
        except ifc.InterfaceRefused as exc:
            raise WorkspaceRefused("prepare", exc.code, exc.detail) from None
        lease_id = lease.lease_id
    body = {"state": "intended", "path": path, "branch": branch,
            "base_sha": base, "base_ref": base_ref, "clone": clone,
            "lease_id": lease_id, "owner": owner, "cap": cap,
            "attach": attach, "at": clock.now(at)}
    _event(governor, lane, at, body)
    if attach:
        made = git(["worktree", "add", path, branch], clone)
    else:
        made = git(["worktree", "add", "-b", branch, path, base], clone)
    if made.returncode != 0:
        raise WorkspaceRefused(
            "prepare", ifc.ADAPTER_REFUSED,
            "the worktree was not made (%s)"
            % ((made.stderr or made.stdout or "").strip()[-300:],))
    ok, why = _is_worktree(path, branch, base)
    if not ok:
        raise WorkspaceRefused("prepare", ifc.ADAPTER_UNKNOWN,
                               "the worktree does not read back: %s" % (why,))
    _event(governor, lane, at, dict(body, state="prepared"))
    return {"state": "prepared", "path": path, "branch": branch,
            "base_sha": base, "lease_id": lease_id}


def confirm(host, sid, path, folder=None):
    """The host shows the session in the folder: a workspace, and that cwd.

    The workspace id is the host's own opaque name (`wd_...`), so it is asked
    for and not compared with the folder; the folder is the session's `cwd`,
    and that is what must read back.
    """
    if host is None or sid is None:
        raise WorkspaceRefused("confirm", ifc.ARGUMENT_MISSING,
                               "a session is needed to confirm a folder")
    record = host.session(sid)
    metadata = getattr(record, "metadata", None) or {}
    named = getattr(record, "workspace_id", None) or metadata.get("workspace_id")
    if not named:
        raise WorkspaceRefused(
            "confirm", ifc.ADAPTER_UNKNOWN,
            "the host names no workspace for %s, so the folder is not shown"
            % (sid,))
    cwd = getattr(record, "cwd", None) or metadata.get("cwd")
    if not cwd:
        raise WorkspaceRefused(
            "confirm", ifc.ADAPTER_UNKNOWN,
            "the host names workspace %r for %s and no folder, so the start "
            "cannot be shown to be in %r" % (str(named)[:80], sid,
                                             str(path)[:80]))
    if os.path.normcase(str(cwd)) != os.path.normcase(str(path)):
        raise WorkspaceRefused(
            "confirm", ifc.HEAD_MOVED,
            "the host shows the folder %r for %s, not %r"
            % (str(cwd)[:80], sid, str(path)[:80]))
    if folder and os.path.normcase(str(cwd)) != os.path.normcase(str(folder)):
        raise WorkspaceRefused(
            "confirm", ifc.HEAD_MOVED,
            "the host shows cwd %r for %s, not the folder %r"
            % (str(cwd)[:80], sid, str(folder)[:80]))
    return {"state": "confirmed", "workspace_id": str(named), "cwd": cwd}


def release(governor, lane, at=None):
    """The lease back; the folder only when its work is provably on the remote.

    The folder and its lease go together: both when the work is on the remote
    (the folder is removed and the lease released), and never while the folder
    still holds work the remote lacks (STO-2's `complete_lane` then refuses the
    close `LEASE_HELD`, which is the point). The folder is removed only when it
    is clean **and** its HEAD is on the remote branch (equal, or an ancestor of
    it — a folder still at its base loses nothing); a dirty tree, a missing
    branch or a commit the branch lacks keeps the folder, and the record says
    which. Nothing is deleted on a guess.
    """
    import clock
    lane_name = _lane(lane)
    row = recorded(governor, lane_name) or {}
    _store, leases = _stores(governor)
    path = str(row.get("path") or folder_path(governor, lane_name))
    branch = str(row.get("branch") or branch_of(lane_name))
    body = {"state": "released", "path": path, "branch": branch,
            "at": clock.now(at)}
    if not _exists(path):
        _release_lease(leases, lane_name)
        _event(governor, lane_name, at, dict(body, state="released_missing"))
        return {"state": "released", "path": path, "branch": branch,
                "folder": "absent", "detail": "the folder was already gone"}
    kept = ""
    base = str(row.get("base_sha") or "")
    why = _dirty(path)
    if why:
        kept = "%s has changes: %s" % (path, why)
    here_run = git(["rev-parse", "HEAD"], path)
    here = (here_run.stdout or "").strip()
    if not kept and (here_run.returncode != 0 or len(here) != 40):
        kept = "its HEAD cannot be read"
    if not kept:
        host = getattr(governor, "code_host", None)
        head = None
        if host is not None:
            try:
                head = host.read_head(branch)
            except ifc.InterfaceRefused as exc:
                if exc.code != ifc.ADAPTER_UNKNOWN:
                    raise WorkspaceRefused("release", exc.code,
                                           exc.detail or exc.code) from None
                head = None
        if head is None:
            kept = "the remote branch %r is not there" % (branch,)
        elif head != here and here != base:
            # the folder's commits must be on the remote: HEAD an ancestor of
            # the branch, never ahead of it. A folder still at its base holds
            # nothing of the lane's, so it may go.
            fetched = git(["fetch", "--quiet", "origin", branch], path)
            run = git(["merge-base", "--is-ancestor", here, head], path) \
                if fetched.returncode == 0 else None
            if run is None or run.returncode != 0:
                kept = ("it is at %s and the remote branch is at %s: the folder "
                        "holds work the remote does not"
                        % ((here or "")[:12], (head or "")[:12]))
    if kept:
        # a folder that stays keeps its lease: the store does not release a
        # worktree lease while its folder is on disk (STO-2)
        _event(governor, lane_name, at,
               dict(body, state="released_kept", reason=kept))
        return {"state": "released", "path": path, "branch": branch,
                "folder": "kept", "reason": kept}
    removed = git(["worktree", "remove", path], _clone_of(governor, row))
    if removed.returncode != 0:
        raise WorkspaceRefused("release", ifc.ADAPTER_REFUSED,
                               "the worktree was not removed (%s)"
                               % ((removed.stderr or "").strip()[-200:],))
    _release_lease(leases, lane_name)
    _event(governor, lane_name, at, dict(body, head=here))
    return {"state": "released", "path": path, "branch": branch,
            "folder": "removed", "head": here}


def abandon(governor, lane, at=None):
    """Give an empty folder back: clean, at its base, nothing to lose.

    A folder with a commit of its own, a change, or an unreadable HEAD is
    refused — its work is not on the remote, so it stays.
    """
    import clock
    lane_name = _lane(lane)
    row = recorded(governor, lane_name) or {}
    _store, leases = _stores(governor)
    path = str(row.get("path") or folder_path(governor, lane_name))
    branch = str(row.get("branch") or branch_of(lane_name))
    base = str(row.get("base_sha") or "")
    if not _exists(path):
        _release_lease(leases, lane_name)
        _event(governor, lane_name, at,
               {"state": "abandoned_missing", "path": path, "branch": branch,
                "at": clock.now(at)})
        return {"state": "abandoned", "path": path, "detail": "already gone"}
    why = _dirty(path)
    if why:
        raise WorkspaceRefused("abandon", ifc.REQUEST_INVALID,
                               "%s has changes and is not removed: %s"
                               % (path, why))
    here = git(["rev-parse", "HEAD"], path).stdout.strip()
    if not base or here != base:
        raise WorkspaceRefused(
            "abandon", ifc.HEAD_MOVED,
            "%s is at %s, not at its base %s: it holds work, so it stays"
            % (path, (here or "")[:12], (base or "")[:12]))
    clone = _clone_of(governor, row)
    removed = git(["worktree", "remove", path], clone)
    if removed.returncode != 0:
        raise WorkspaceRefused("abandon", ifc.ADAPTER_REFUSED,
                               "the worktree was not removed (%s)"
                               % ((removed.stderr or "").strip()[-200:],))
    git(["branch", "-D", branch], clone)
    _release_lease(leases, lane_name)
    _event(governor, lane_name, at,
           {"state": "abandoned", "path": path, "branch": branch,
            "at": clock.now(at)})
    return {"state": "abandoned", "path": path, "branch": branch}


def _clone_of(governor, row):
    clone = (row or {}).get("clone") or _config(governor).get("repo_checkout")
    return clone if isinstance(clone, str) and os.path.isdir(clone) else "."


def _release_lease(leases, lane):
    if leases is None:
        return None
    one = _held_lease(leases, lane)
    if one is None:
        return None
    try:
        return leases.release(one.lease_id, one.owner_id)
    except Exception:                          # noqa: BLE001 - named by caller
        return None
