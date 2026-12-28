#!/usr/bin/env python3
"""closure_residual — the residual set as the stores hold it (CLO-2, CLO-3, CLO-5).

A close is refused while anything is outstanding, and the outstanding set is
**read from the stores**, never taken from the closer's list (CLO-3 R11). Every
source is read through the module that owns it and is `read`, `failed` or
`not_given`:

| source | read through | a residual is |
|---|---|---|
| open incidents of this lane | `incidents_store.open_incidents` | one of the ticket's lane, or of a lane the store cannot name |
| unsettled remote writes | `RemoteWriter.pending` (LED-4) | one intent still INTENDED, WRITTEN or OUTCOME_UNKNOWN |
| held leases of this lane or its session | `LeaseStore.held` (STO-2) | one lease this lane holds, by scope or owner |
| an unaccepted restore | `resume.unaccepted_restore` (LED-1) | the drill id |
| open findings | `closure_store.open_findings` (CLO-3) | a finding with no open owning ticket besides this one |
| the ticket's branch | `git` (CLO-2) | uncommitted work; a head no remote has; a head the landed commit does not contain |
| the runs of the landed commit | `CodeHost.runs_for_commit` / `read_run` (CLO-5) | a red check with no later green run of the same check on the same tree |

**The ticket.** It must be in the ledger, compared exactly as the ledger spells
it: a key it does not hold is `ticket_unknown`, never a clean set in lower case.
Its **lane** and **branch** come from the ledger — the branch from the ticket's
row, the lane from the session slot of its **latest** run, and only that run: a
ticket whose latest run has no session has no lane, and an older run never
answers for it (`not_given`, refused). Both are written by `Ledger.bind_run`.

**Ownership.** The ticket being closed owns nothing here: its own residuals are
exactly what this check exists to refuse. A residual is owned only by **another**
ticket that exists and is not `DONE`. One refusal per unowned residual.

**Green is one word.** A run is clean only when its status is `GREEN` from
`core/merge_train.py`; `RED` gives the red checks, and every other word — a word
nobody knows, a run with no job names, no run at all — is a residual or
`not_given`, never a pass.

**Time is the order (B5).** A healing run must be another run of the *same*
check, green, on the *same* tree, and it must have **started after** the one that
failed: `RunView.started_at`, `None` = unknown = refused.

**The two reads that are not the database.** The worktree read and the run read
are network calls. Both can be **handed in** (`read_branch`, `read_runs`): a
caller that closes inside one unit makes them before it, hands them in, and reads
them again after (N2, N3). `repo` is the worktree path and `run_repo` the
`owner/name` the host names a repository by; they are two arguments because they
are two things.

**Counts (CTL-2).** `found`, `read` and `failed` over the sources; a failed source
refuses with the counts and a source that was not given refuses as well. A git
read that cannot answer is a **failed** source with its reason ("cannot tell"),
never "not contained". Files the request rests on are read through
`gate_base.read_required`.

Stdlib only, Python 3.10.
"""
import argparse
import json
from datetime import datetime
import os
import re
import sqlite3
import subprocess
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ab_git  # noqa: E402
import closure_store  # noqa: E402
import gate_base  # noqa: E402
import incidents_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import lease_store as lease_module  # noqa: E402
import merge_train  # noqa: E402
import remote_writes  # noqa: E402
import resume  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureResidual"
SOURCE_STATES = ("read", "failed", "not_given")
RESIDUAL_KINDS = ("incident", "remote_write", "lease", "restore", "findings",
                  "uncommitted_work", "unpushed_commit", "run_not_green",
                  "healed_check")
#: The host's words, from the one place core holds them (`merge_train`): a run is
#: clean only on GREEN; RED names the checks that failed; anything else is
#: neither and is reported as such (B1).
GREEN = merge_train.GREEN
RED = merge_train.RED
GIT_TIMEOUT = 120
#: L5: the interface carries one moment spelling, UTC with `Z`; anything else is
#: unknown, and unknown never heals anything.
MOMENT = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
_GIT_ENV = [None]


def git_env():
    """The clean git environment of `core/ab_git`, and no prompt can hang (L7)."""
    if _GIT_ENV[0] is None:
        env = dict(ab_git._clean_env())
        env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="")
        _GIT_ENV[0] = env
    return _GIT_ENV[0]


def moment(text):
    """A moment this interface can carry, or None (L5)."""
    if not isinstance(text, str) or not MOMENT.match(text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
SHA = re.compile(r"^[0-9a-f]{40}$")
BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")

CODES = (
    "store_unreadable",
    "ticket_unknown",
    "sources_incomplete",
    "sources_not_given",
    "residual_unowned",
    "intent_not_open",
)


class ResidualRefused(RuntimeError):
    """A documented refusal: the set cannot be read, or cannot be certified."""

    def __init__(self, call, code, detail=None, counts=None):
        if code not in CODES:
            raise ValueError("%r is not a documented refusal code of %s"
                             % (code, INTERFACE))
        self.call = str(call)
        self.code = code
        self.detail = detail
        self.counts = dict(counts or {})
        parts = [f"{INTERFACE}.{self.call} refused: {code}"]
        if self.counts:
            parts.append("found {found}, read {read}, failed {failed}".format(
                **{name: self.counts.get(name, 0)
                   for name in ("found", "read", "failed")}))
        if detail:
            parts.append(str(detail))
        super().__init__(": ".join(parts))


class Source(NamedTuple):
    name: str
    state: str
    detail: str = ""
    found: int = 0

    def as_dict(self):
        return {"name": self.name, "state": self.state, "detail": self.detail,
                "found": self.found}


class Residual(NamedTuple):
    kind: str
    what: str
    owner: str = None
    owned: bool = False
    detail: str = ""

    def as_dict(self):
        return {"kind": self.kind, "what": self.what, "owner": self.owner,
                "owned": self.owned, "detail": self.detail}


class Result(NamedTuple):
    ticket: str
    residuals: tuple = ()
    refusals: tuple = ()
    sources: tuple = ()
    counts: dict = None
    settling: tuple = ()

    @property
    def usable(self):
        return not self.refusals

    def as_dict(self):
        return {"ok": self.usable, "ticket": self.ticket,
                "counts": dict(self.counts or {}),
                "residuals": [one.as_dict() for one in self.residuals],
                "refusals": [{"code": code, "detail": detail}
                             for code, detail in self.refusals],
                "settling": [{"intent_id": one[0], "kind": one[1],
                              "state": one[2]} for one in self.settling],
                "sources": [one.as_dict() for one in self.sources]}


class Ticket(NamedTuple):
    """What the ledger holds about the ticket being closed."""

    key: str
    state: str
    branch: str = None
    lane: str = None
    session_id: str = None


def _counts(sources):
    found = sum(1 for one in sources if one.state in ("read", "failed"))
    read = sum(1 for one in sources if one.state == "read")
    failed = sum(1 for one in sources if one.state == "failed")
    return {"found": found, "read": read, "failed": failed}


def _row(conn, sql, args, call):
    try:
        return conn.execute(sql, args).fetchone()
    except sqlite3.Error as exc:
        raise ResidualRefused(call, "store_unreadable",
                              f"{type(exc).__name__}: {exc}") from None


def ticket_of(conn, ticket):
    """The ticket as the ledger spells it, with its lane and branch.

    The lane is taken from the session slot of the ticket's **latest** run and
    from no earlier one: a run that has no session leaves the lane unknown, and
    unknown is answered as such, never with another run's lane (B5).
    """
    if not isinstance(ticket, str) or not ticket.strip():
        raise ResidualRefused("check", "ticket_unknown",
                              f"a ticket key is required, not "
                              f"{type(ticket).__name__}")
    row = _row(conn, "SELECT key, state, branch FROM tickets WHERE key=?",
               (ticket,), "ticket")
    if row is None:
        raise ResidualRefused(
            "check", "ticket_unknown",
            f"the ledger holds no ticket {ticket!r}; a close is certified for the "
            f"key the ledger carries, in its own letters (B2)")
    lane = None
    latest = _row(conn, "SELECT session_id FROM runs WHERE ticket_key=? "
                        "ORDER BY attempt_no DESC, rowid DESC LIMIT 1",
                  (ticket,), "lane")
    session_id = None
    if latest is not None:
        session_id = (latest["session_id"] or "").strip() or None
    if session_id:
        slot = _row(conn, "SELECT lane FROM slot_leases WHERE session_id=? "
                          "ORDER BY taken_at DESC, rowid DESC LIMIT 1",
                    (session_id,), "lane")
        if slot is not None:
            lane = (slot["lane"] or "").strip() or None
    return Ticket(key=row["key"], state=row["state"], branch=row["branch"],
                  lane=lane, session_id=session_id)


def owned_by(conn, owner, ticket):
    """Another ticket that exists and is not DONE owns the residual.

    One rule for residuals and findings (CLO-3, r33). The named limit: the owner
    is looked up in **this project's own store**, so a ticket of another project
    or another tracker is no owner here, and the row is refused.
    """
    if not isinstance(owner, str) or not owner.strip():
        return False
    if owner == ticket:
        return False          # the closing ticket owns nothing
    row = _row(conn, "SELECT state FROM tickets WHERE key=?", (owner,),
               "ownership")
    return row is not None and row["state"] != "DONE"


# ---------------------------------------------------------------------------
# The sources that are the store's.
# ---------------------------------------------------------------------------

def _incidents(conn, ticket, sources, residuals):
    if ticket.lane is None:
        sources.append(Source("incidents", "not_given",
                              "the ledger names no lane for this ticket, so its "
                              "incidents cannot be told from another lane's"))
        return
    try:
        rows = incidents_store.open_incidents(conn)
    except Exception as exc:
        sources.append(Source("incidents", "failed",
                              f"{type(exc).__name__}: {exc}"))
        return
    mine = [row for row in rows
            if (row.get("lane") or "").strip() in (ticket.lane, "")]
    sources.append(Source("incidents", "read",
                          f"{len(mine)} of {len(rows)} open in this lane",
                          len(mine)))
    for row in mine:
        residuals.append(Residual(
            "incident", str(row.get("id")), None, False,
            f"lane {row.get('lane')!r} is blocked until the owner closes the "
            f"incident with a record (STO-4)"))


def _remote_writes(path, conn, ticket, sources, residuals, own_intents):
    """The open writes, minus the ones the caller is settling itself.

    `own_intents` names exact intent ids the caller is concluding in its own
    unit; they are reported as `settling` and are not residuals. An id that is
    not an open write **of this ticket** is refused: settling somebody else's
    write would hide it from that ticket's close.
    """
    writer = None
    try:
        writer = remote_writes.RemoteWriter(
            path, lane=INTERFACE, policy=None, repo=INTERFACE)
        pending = writer.pending()
    except Exception as exc:
        sources.append(Source("remote_writes", "failed",
                              f"{type(exc).__name__}: {exc}"))
        return
    finally:
        if writer is not None:
            writer.close()
    mine = {one.intent_id: one for one in pending}
    settling = []
    for intent_id in own_intents or ():
        held = mine.get(intent_id)
        if held is None or held.ticket_key != ticket.key:
            raise ResidualRefused(
                "check", "intent_not_open",
                f"{intent_id!r} is not an open write of ticket {ticket.key!r}: a "
                f"caller settles its own writes, never another ticket's")
        settling.append((held.intent_id, held.kind, held.state))
    sources.append(Source("remote_writes", "read",
                          f"{len(pending) - len(settling)} open, "
                          f"{len(settling)} being settled",
                          len(pending) - len(settling)))
    for intent in pending:
        if intent.intent_id in {one[0] for one in settling}:
            continue
        owner = intent.ticket_key
        residuals.append(Residual(
            "remote_write", intent.intent_id,
            owner if isinstance(owner, str) else None,
            owned_by(conn, owner, ticket.key),
            f"{intent.kind} for {intent.target!r} is {intent.state} (LED-4)"))
    return settling


def _is_this_lane(lease, ticket):
    """By scope **or** owner: the session's, or one whose scope/owner names the lane.

    The letters are folded the way the lease store folds a session and a scope, so
    a session id in another case is the same session (B5).
    """
    scope = str(getattr(lease, "scope", "") or "").replace("\\", "/").rstrip("/")
    owner = str(getattr(lease, "owner_id", "") or "").replace("\\", "/").rstrip("/")
    session = (ticket.session_id or "").strip()
    lane = (ticket.lane or "").strip()

    def folds(value, wanted):
        if not wanted or not value:
            return False
        left, right = value.casefold(), wanted.casefold()
        return left == right or left.endswith("/" + right)

    if session and (folds(scope, session) or folds(owner, session)):
        return True
    return bool(lane and (folds(scope, lane) or folds(owner, lane)))


def _leases(path, ticket, sources, residuals):
    if ticket.lane is None:
        sources.append(Source("leases", "not_given",
                              "the ledger names no lane for this ticket, so its "
                              "leases cannot be told from another lane's"))
        return
    store = None
    try:
        store = lease_module.LeaseStore(path)
        held = store.held()
    except Exception as exc:
        sources.append(Source("leases", "failed", f"{type(exc).__name__}: {exc}"))
        return
    finally:
        if store is not None:
            store.close()
    mine = [lease for lease in held if _is_this_lane(lease, ticket)]
    sources.append(Source("leases", "read",
                          f"{len(mine)} of {len(held)} held are this lane's",
                          len(mine)))
    for lease in mine:
        residuals.append(Residual(
            "lease", lease.lease_id, None, False,
            f"{lease.kind} on {lease.scope!r} is held by {lease.owner_id!r} until "
            f"its owner releases it (STO-2)"))


def _restore(conn, sources, residuals):
    try:
        drill = resume.unaccepted_restore(conn)
    except Exception as exc:
        sources.append(Source("restore", "failed", f"{type(exc).__name__}: {exc}"))
        return
    sources.append(Source("restore", "read",
                          "no unaccepted restore" if drill is None else drill,
                          0 if drill is None else 1))
    if drill is not None:
        residuals.append(Residual(
            "restore", str(drill), None, False,
            "a restore has not been accepted, so nothing after it is trusted "
            "(LED-1)"))


def _findings(conn, ticket, sources, residuals):
    try:
        store = closure_store.ClosureStore(ledger_module.Ledger(conn=conn))
        open_findings = store.open_findings(conn, ticket.key)
    except closure_store.ClosureRefused as exc:
        sources.append(Source("findings", "failed",
                              f"{exc.code}: {exc.detail}"))
        return
    sources.append(Source("findings", "read", f"{len(open_findings)} open",
                          len(open_findings)))
    for finding in open_findings:
        if finding.source == "council":
            # CLO-3 R24 (COU-4, r33/r35): a council finding neither holds nor
            # needs a ticket -- it is listed in the Done ask, never a residual
            continue
        owner = finding.owner_ticket
        residuals.append(Residual(
            "findings", finding.finding_id,
            owner if isinstance(owner, str) else None,
            owned_by(conn, owner, ticket.key),
            f"{finding.source} finding still open: {finding.summary}"))


# ---------------------------------------------------------------------------
# The worktree and its branch.
# ---------------------------------------------------------------------------

def _git(repo, *args):
    """(ok, output-or-reason): a git that cannot answer is never a "no"."""
    try:
        run = subprocess.run(["git", "-C", str(repo), *args],
                             capture_output=True, text=True,
                             timeout=GIT_TIMEOUT, env=git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"git {args[0]} did not answer: {type(exc).__name__}: {exc}"
    if run.returncode != 0:
        detail = (run.stderr or run.stdout).strip().splitlines()
        return False, f"git {args[0]} refused: {detail[-1] if detail else ''}"
    return True, (run.stdout or "").strip()


def _git_code(repo, *args):
    """(returncode, stdout, stderr) — for git's own three-way answers."""
    try:
        run = subprocess.run(["git", "-C", str(repo), *args],
                             capture_output=True, text=True,
                             timeout=GIT_TIMEOUT, env=git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "", f"{type(exc).__name__}: {exc}"
    return run.returncode, (run.stdout or "").strip(),         (run.stderr or "").strip()


def _cannot_tell(why):
    return ResidualRefused(
        "remote_branch", "store_unreadable",
        f"cannot tell: {why}")


class BranchState(NamedTuple):
    """The worktree answer: the two heads, the dirt, and what contains what."""

    head: str
    remote: str
    dirty: bool
    local_landed: bool
    remote_landed: bool

    @property
    def complete(self):
        """Landed contains the local head, and the remote head too if it exists."""
        return self.local_landed and (not self.remote or self.remote_landed)


def _has_object(repo, sha):
    code, _out, _err = _git_code(repo, "cat-file", "-e", "%s^{commit}" % sha)
    return code == 0


def _is_ancestor(repo, older, newer):
    """True / False, or None when git cannot answer (never read as False)."""
    code, _out, _err = _git_code(repo, "merge-base", "--is-ancestor", older,
                                 newer)
    if code == 0:
        return True
    if code == 1:
        return False
    return None


def _fetch_landed(repo, landed):
    """Bring the landed commit itself (L2), then fall back to every head."""
    code, _out, err = _git_code(repo, "fetch", "--quiet", "--no-tags", "origin",
                                landed)
    if code == 0:
        return
    code, _out, err = _git_code(repo, "fetch", "--quiet", "--no-tags", "origin",
                                "+refs/heads/*:refs/remotes/origin/*")
    if code == 0:
        return
    raise _cannot_tell(f"the landed commit could not be fetched: {err}")


def _bring(repo, sha):
    """The object must be here to ask a question about it."""
    if _has_object(repo, sha):
        return True
    _git_code(repo, "fetch", "--quiet", "--no-tags", "origin", sha)
    return _has_object(repo, sha)


def worktree_state(repo, branch, landed_commit):
    """The worktree answer for the ledger's branch, at the landed commit.

    `head` is `refs/heads/<branch>`; `remote` is the remote's head of that branch
    or "" when the branch is gone — a missing branch is an answer, not an error.
    **With a landed commit, the only pass is: the landed commit contains the local
    head and the remote head too when the branch still exists** (L1); a pushed
    branch the landed commit does not contain is unpushed work by this rule.
    The landed commit itself is fetched first (L2), bounded to it and then to every
    head; a directory that cannot tell answers `cannot tell` (B3).
    """
    if not repo:
        raise ResidualRefused("remote_branch", "sources_not_given",
                              "the lane's worktree was not given, so its branch "
                              "cannot be read back")
    if not isinstance(repo, (str, os.PathLike)):
        raise ResidualRefused("remote_branch", "sources_not_given",
                              f"the worktree is a path, not "
                              f"{type(repo).__name__}")
    if not isinstance(branch, str) or not BRANCH.fullmatch(branch):
        raise ResidualRefused(
            "remote_branch", "sources_not_given",
            f"the ledger names no usable branch for this ticket ({branch!r})")
    _fetch_landed(repo, landed_commit)
    _git_code(repo, "fetch", "--quiet", "--no-tags", "origin",
              "+refs/heads/%s:refs/remotes/origin/%s" % (branch, branch))
    ok, head = _git(repo, "rev-parse", "--verify", "--quiet",
                    "refs/heads/%s" % branch)
    if not ok or not SHA.fullmatch(head):
        raise ResidualRefused(
            "remote_branch", "store_unreadable",
            f"the worktree has no branch {branch!r} (the ledger's branch)")
    ok, status = _git(repo, "status", "--porcelain")
    if not ok:
        raise _cannot_tell(status)
    ok, listing = _git(repo, "ls-remote", "origin",
                       "refs/heads/%s" % branch)
    if not ok:
        raise _cannot_tell(listing)
    remote = listing.split()[0] if listing.split() else ""
    local_landed = _is_ancestor(repo, head, landed_commit)
    if local_landed is None:
        raise _cannot_tell(f"git cannot say whether {landed_commit} contains "
                           f"{head}")
    remote_landed = False
    if remote:
        if not _bring(repo, remote):
            raise _cannot_tell(f"the remote head {remote} is not here")
        remote_landed = _is_ancestor(repo, remote, landed_commit)
        if remote_landed is None:
            raise _cannot_tell(f"git cannot say whether {landed_commit} "
                               f"contains {remote}")
    return BranchState(head=head, remote=remote, dirty=bool(status),
                       local_landed=bool(local_landed),
                       remote_landed=bool(remote_landed))


def _as_state(value):
    """A BranchState, or the four-part answer a caller hands in (N2/N3)."""
    if isinstance(value, BranchState):
        return value
    if isinstance(value, (list, tuple)) and len(value) == 4:
        head, remote, dirty, complete = value
        return BranchState(head=str(head), remote=str(remote or ""),
                           dirty=bool(dirty), local_landed=bool(complete),
                           remote_landed=bool(complete))
    return None


def _branch(ticket, sources, residuals, outcome, landed_commit):
    """The worktree read, already made (N7: git is called once per check)."""
    if outcome is None:
        sources.append(Source("remote_branch", "not_given",
                              "no worktree was given"))
        return
    kind, value = outcome
    if kind == "refused":
        sources.append(Source("remote_branch",
                              "not_given" if value.code == "sources_not_given"
                              else "failed", value.detail))
        return
    if kind == "error":
        sources.append(Source("remote_branch", "failed",
                              f"{type(value).__name__}: {value}"))
        return
    state = _as_state(value)
    if state is None:
        sources.append(Source("remote_branch", "failed",
                              f"the branch read answered {value!r}, which is not "
                              f"(head, remote, dirty, complete)"))
        return
    sources.append(Source("remote_branch", "read",
                          f"{ticket.branch} at {state.head}, remote "
                          f"{state.remote or 'no such branch'}", 1))
    if state.dirty:
        residuals.append(Residual(
            "uncommitted_work", state.head, None, False,
            "the worktree holds changes that are in no commit (CLO-2)"))
    if state.complete:
        return
    residuals.append(Residual(
        "unpushed_commit", state.head, None, False,
        f"branch {ticket.branch!r} is at {state.head} here and "
        f"{state.remote or 'gone'} on the remote, and the landed commit "
        f"{landed_commit} does not contain both heads (CLO-2)"))


# ---------------------------------------------------------------------------
# The runs of the landed commit.
# ---------------------------------------------------------------------------

def _jobs(run):
    return tuple(getattr(run, "jobs", ()) or ())


def _run_walks(runs, residuals):
    """Every red check of the landed commit, and every run that is not green."""
    claims = []
    for run in runs:
        status = getattr(run, "status", None)
        jobs = _jobs(run)
        if status == RED:
            if not jobs:
                residuals.append(Residual(
                    "run_not_green", run.run_id, None, False,
                    "the run is red and names no job, so no check is shown red "
                    "either"))
                continue
            for job in jobs:
                claims.append((job, run))
            continue
        if status == GREEN:
            if not jobs:
                residuals.append(Residual(
                    "run_not_green", run.run_id, None, False,
                    "a green run that names no job certifies no check"))
            continue
        residuals.append(Residual(
            "run_not_green", run.run_id, None, False,
            f"the run's status is {status!r}, which is neither {GREEN!r} nor "
            f"{RED!r}: it is not green (B1)"))
    return claims


# ---------------------------------------------------------------------------
# The check.
# ---------------------------------------------------------------------------

def check(conn, ticket, path, landed_commit, repo=None, host=None, claims=(),
          evidence=(), read_branch=None, read_runs=None, run_repo=None,
          own_intents=()):
    """The residual set, one refusal per unowned residual.

    `ticket` must be the key the ledger holds. `repo` is the **worktree path** git
    reads and `run_repo` the `owner/name` the code host names a repository by —
    two arguments for two things (N2). `landed_commit` is the commit the closure
    record was issued for; the branch read and the run read are both about it.

    `read_branch` and `read_runs` are the two network reads. **A caller that
    closes inside one unit makes them before that unit, hands them in and reads
    them again after it** (N2, N3); without them this function makes the reads
    itself, and a read that cannot answer is a failed source.
    """
    if not isinstance(landed_commit, str) or not SHA.fullmatch(landed_commit):
        raise ResidualRefused(
            "check", "sources_not_given",
            f"the landed commit is required, 40 lower-case hex, not "
            f"{landed_commit!r}: a close is certified at the commit it landed "
            f"(L3)")
    ticket_row = ticket_of(conn, ticket)
    _evidence(evidence)

    branch_outcome = _make_read(
        read_branch,
        None if (repo is None and read_branch is None)
        else (lambda: worktree_state(repo, ticket_row.branch, landed_commit)))
    runs_outcome = _make_read(
        read_runs,
        None if (read_runs is None and (host is None or not run_repo))
        else (lambda: host.runs_for_commit(run_repo, landed_commit)))

    sources = []
    residuals = []
    _incidents(conn, ticket_row, sources, residuals)
    settling = _remote_writes(path, conn, ticket_row, sources, residuals,
                              own_intents)
    _leases(path, ticket_row, sources, residuals)
    _restore(conn, sources, residuals)
    _findings(conn, ticket_row, sources, residuals)
    _branch(ticket_row, sources, residuals, branch_outcome,
            landed_commit)
    _healed(ticket_row, sources, residuals, claims, runs_outcome, landed_commit)
    counts = _counts(sources)
    failed = [one for one in sources if one.state == "failed"]
    if failed:
        raise ResidualRefused(
            "check", "sources_incomplete",
            "; ".join(f"{one.name}: {one.detail}" for one in failed),
            counts=counts)
    missing = [one for one in sources if one.state == "not_given"]
    if missing:
        raise ResidualRefused(
            "check", "sources_not_given",
            "; ".join(f"{one.name}: {one.detail}" for one in missing),
            counts=counts)
    refusals = tuple(
        ("residual_unowned",
         f"{one.kind} {one.what!r} has no open owning ticket besides this one: "
         f"{one.detail}")
        for one in residuals if not one.owned)
    return Result(ticket=ticket_row.key, residuals=tuple(residuals),
                  refusals=refusals, sources=tuple(sources), counts=counts,
                  settling=tuple(settling))


def _make_read(reader, fallback):
    """(kind, value) for one of the two network reads, made once (N7)."""
    if reader is not None:
        try:
            return ("ok", reader())
        except ResidualRefused as exc:
            return ("refused", exc)
        except Exception as exc:
            return ("error", exc)
    if fallback is None:
        return None
    return _make_read(fallback, None)


def _healed(ticket, sources, residuals, claims, runs_outcome, landed_commit):
    if runs_outcome is None:
        sources.append(Source("runs", "not_given",
                              "no code host and no run read was given, so the "
                              "runs of the landed commit are not read"))
        return
    kind, value = runs_outcome
    if kind == "refused":
        sources.append(Source("runs",
                              "not_given" if value.code == "sources_not_given"
                              else "failed", value.detail))
        return
    if kind == "error":
        sources.append(Source("runs", "failed", f"{type(value).__name__}: {value}"))
        return
    runs = list(value)
    if not runs:
        sources.append(Source("runs", "not_given",
                              f"no run of {landed_commit} was read, so nothing "
                              f"shows a check green (B1)"))
        return
    elsewhere = [run for run in runs
                 if getattr(run, "sha", None) != landed_commit]
    if elsewhere:
        sources.append(Source(
            "runs", "failed",
            "a run of another tree answered for the landed commit: "
            + ", ".join(f"{run.run_id} at {getattr(run, 'sha', None)!r}"
                        for run in elsewhere[:3])))
        return
    red = _run_walks(runs, residuals)
    read = 0
    seen = set()
    for check_name, failed in red:
        if (check_name, failed.run_id) in seen:
            continue
        seen.add((check_name, failed.run_id))
        read += 1
        run_id, why = _heal_in(runs, check_name, failed)
        if run_id:
            continue
        residuals.append(Residual("healed_check", check_name, None, False, why))
    for claim in claims:
        if not isinstance(claim, (list, tuple)) or len(claim) != 2:
            residuals.append(Residual(
                "healed_check", str(claim), None, False,
                f"{claim!r} is not (check, failed run id), so nothing shows it "
                f"is green (CLO-5)"))
            continue
        check_name, failed_run_id = claim
        if not isinstance(check_name, str) or not check_name.strip() or \
                not isinstance(failed_run_id, str) or not failed_run_id.strip():
            residuals.append(Residual(
                "healed_check", str(claim), None, False,
                f"{claim!r} does not name a check and a run, so nothing shows "
                f"it is green (CLO-5)"))
            continue
        if (check_name, failed_run_id) in seen:
            continue
        seen.add((check_name, failed_run_id))
        failed = [run for run in runs if run.run_id == failed_run_id]
        if not failed:
            residuals.append(Residual(
                "healed_check", check_name, None, False,
                f"run {failed_run_id} is not among the runs of "
                f"{landed_commit}, so the claim cannot be checked"))
            continue
        read += 1
        run_id, why = _heal_in(runs, check_name, failed[0])
        if run_id:
            continue
        residuals.append(Residual("healed_check", check_name, None, False, why))
    sources.append(Source("runs", "read", f"{len(runs)} run(s), {read} red "
                                         f"check(s) read", len(runs)))


def _heal_in(runs, check_name, failed):
    """A heal among the runs already read: same tree, same check, later, green."""
    if getattr(failed, "status", None) != RED:
        return None, (f"run {failed.run_id} is "
                      f"{getattr(failed, 'status', None)!r}, not a red run")
    if check_name not in _jobs(failed):
        return None, f"run {failed.run_id} did not run {check_name}"
    started = moment(getattr(failed, "started_at", None))
    if started is None:
        return None, (f"run {failed.run_id} does not say when it started in the "
                      f"one format the interface carries (UTC with Z), so nothing "
                      f"can be shown to come after it (L5)")
    for run in runs:
        if run.run_id == failed.run_id:
            continue
        if getattr(run, "sha", None) != getattr(failed, "sha", None):
            continue
        if getattr(run, "status", None) != GREEN:
            continue
        if check_name not in _jobs(run):
            continue
        later = moment(getattr(run, "started_at", None))
        if later is None or later <= started:
            continue
        return run.run_id, None
    return None, (f"{check_name} failed in run {failed.run_id} and no later green "
                  f"run of it passed on that tree (CLO-5)")


def _evidence(evidence):
    """The request's own file inputs, through the one input reader (CTL-2)."""
    sources = []
    for entry in evidence or ():
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise ResidualRefused(
                "check", "sources_not_given",
                f"an evidence input is (name, path), not {entry!r}")
        name, path = entry
        if not isinstance(name, str) or not name.strip() or not isinstance(
                path, (str, os.PathLike)) or not str(path).strip():
            raise ResidualRefused(
                "check", "sources_not_given",
                f"an evidence input needs a name and a path, got {entry!r}")
        sources.append(gate_base.Source(name, str(path), kind="json-object"))
    if not sources:
        return None
    return gate_base.read_required(sources)


# ---------------------------------------------------------------------------
# The command line.
# ---------------------------------------------------------------------------

def open_ledger(path):
    try:
        return ledger_module.Ledger.open(path)
    except schema.SchemaRefused as exc:
        raise ResidualRefused("open", "store_unreadable", str(exc)) from None
    except sqlite3.Error as exc:
        raise ResidualRefused("open", "store_unreadable",
                              f"{type(exc).__name__}: {exc}") from None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="The residual set as the stores hold it (CLO-3).")
    parser.add_argument("--db", required=True, help="the control.db to read")
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--repo", help="the lane's worktree (CLO-2 read-back)")
    parser.add_argument("--landed-commit", help="the commit the record was "
                                               "issued for")
    parser.add_argument("--evidence", action="append", default=[],
                        metavar="NAME=PATH", help="a file the request rests on")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    evidence = []
    for raw in args.evidence:
        name, _, path = raw.partition("=")
        if not name or not path:
            parser.error("--evidence wants NAME=PATH, got %r" % raw)
        evidence.append((name, path))
    ledger = None
    try:
        ledger = open_ledger(args.db)
        result = check(ledger.connection(), args.ticket, args.db,
                       repo=args.repo, evidence=evidence,
                       landed_commit=args.landed_commit)
    except (ResidualRefused, gate_base.InputRefused) as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": getattr(exc, "detail", str(exc)),
                          "counts": getattr(exc, "counts", {})},
                         indent=2, sort_keys=True))
        return 2 if exc.code == "store_unreadable" else 1
    finally:
        if ledger is not None:
            ledger.close()
    print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    return 0 if result.usable else 1


if __name__ == "__main__":
    sys.exit(main())
