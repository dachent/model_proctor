#!/usr/bin/env python3
"""closure_residual — the residual set as the stores hold it (CLO-2, CLO-3, CLO-5).

A close is refused while anything is outstanding, and the outstanding set is
**read from the stores**, never taken from the closer's list (CLO-3 R11). Every
source is read through the module that owns it and is `read`, `failed` or
`not_given`:

| source | read through | a residual is |
|---|---|---|
| open incidents of this lane | `incidents_store.open_incidents` | one incident of the ticket's lane, or of a lane the store cannot name |
| unsettled remote writes | `RemoteWriter.pending` (LED-4) | one intent still INTENDED, WRITTEN or OUTCOME_UNKNOWN |
| held leases of this lane or its session | `LeaseStore.held` (STO-2) | one lease this lane holds |
| an unaccepted restore | `resume.unaccepted_restore` (LED-1) | the drill id |
| open findings | `closure_store.open_findings` (CLO-3) | a finding with no open owning ticket besides this one |
| the ticket's branch | `git ls-remote` + `git status` (CLO-2) | uncommitted work; a last commit no remote has; a branch gone before its commit landed |
| red checks of the landed commit | `CodeHost.runs_for_commit` / `read_run` (CLO-5) | a red check with no later green run of the same check on the same tree |

**The ticket.** It must be in the ledger, compared exactly as the ledger spells
it: a key it does not hold is `ticket_unknown`, never a clean set in lower case
(B2). Its **lane** and **branch** come from the ledger too — the lane from the
session slot of its last run, the branch from the ticket's own row — never from
the caller's worktree (B4, N6). If the ledger cannot name the lane, the lane
sources are `not_given` and the check refuses rather than guessing.

**Ownership (B1).** The ticket being closed owns nothing here: its own residuals
are exactly what this check exists to refuse. A residual is owned only by
**another** ticket that exists and is not `DONE`.

**One refusal per unowned residual**, and a residual that names a ticket the
ledger does not hold refuses on its own.

**Counts (CTL-2).** `found`, `read` and `failed` over the sources; a failed source
refuses with the counts, a source that was not given refuses as well — a check
that cannot read the run history or the branch cannot certify the set. Files the
close request rests on are read through `gate_base.read_required`, so one
readable file among unreadable ones fails with the counts.

**Time is the order (B5).** A healing run must be another run of the *same*
check, green, on the *same* tree as the one that failed, and it must have
**started after** it: `RunView.started_at` (S-PLN-A's field), `None` = unknown =
refused. The run that failed must really have failed and really have run that
check.

Stdlib only, Python 3.10.
"""
import argparse
import json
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

import closure_store  # noqa: E402
import gate_base  # noqa: E402
import incidents_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import lease_store as lease_module  # noqa: E402
import remote_writes  # noqa: E402
import resume  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureResidual"
SOURCE_STATES = ("read", "failed", "not_given")
RESIDUAL_KINDS = ("incident", "remote_write", "lease", "restore", "findings",
                  "uncommitted_work", "unpushed_commit", "healed_check")
GIT_TIMEOUT = 120
SHA = re.compile(r"^[0-9a-f]{40}$")
BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")

CODES = (
    "store_unreadable",
    "ticket_unknown",
    "sources_incomplete",
    "sources_not_given",
    "residual_unowned",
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

    @property
    def usable(self):
        return not self.refusals

    def as_dict(self):
        return {"ok": self.usable, "ticket": self.ticket,
                "counts": dict(self.counts or {}),
                "residuals": [one.as_dict() for one in self.residuals],
                "refusals": [{"code": code, "detail": detail}
                             for code, detail in self.refusals],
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


def _rows(conn, sql, args, call):
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error as exc:
        raise ResidualRefused(call, "store_unreadable",
                              f"{type(exc).__name__}: {exc}") from None


def ticket_of(conn, ticket):
    """The ticket as the ledger spells it, with its lane and branch (B2, B4, N6).

    The lane is the one of the session slot that ran the ticket's latest run: the
    ledger is the only place a lane is written down, and a lane it cannot name is
    `None` — which the callers turn into `not_given`, never into a guess.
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
    lane, session_id = None, None
    runs = _rows(conn, "SELECT session_id FROM runs WHERE ticket_key=? AND "
                       "session_id IS NOT NULL AND session_id != '' "
                       "ORDER BY attempt_no DESC, rowid DESC", (ticket,), "lane")
    for run in runs:
        session_id = run["session_id"]
        slot = _row(conn, "SELECT lane FROM slot_leases WHERE session_id=? "
                          "ORDER BY taken_at DESC, rowid DESC LIMIT 1",
                    (session_id,), "lane")
        if slot is not None:
            lane = slot["lane"]
            break
    return Ticket(key=row["key"], state=row["state"], branch=row["branch"],
                  lane=lane, session_id=session_id)


def _owned(conn, owner, ticket):
    """Another ticket that exists and is not DONE owns the residual (B1)."""
    if not isinstance(owner, str) or not owner.strip():
        return False
    if owner == ticket:
        return False          # the closing ticket owns nothing (B1)
    row = _row(conn, "SELECT state FROM tickets WHERE key=?", (owner,),
               "ownership")
    return row is not None and row["state"] != "DONE"


# ---------------------------------------------------------------------------
# The sources.
# ---------------------------------------------------------------------------

def _incidents(conn, ticket, sources, residuals):
    """This lane's incidents, and those whose lane the store cannot name (B4)."""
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
            if row.get("lane") in (ticket.lane, None, "")]
    sources.append(Source("incidents", "read",
                          f"{len(mine)} of {len(rows)} open in this lane",
                          len(mine)))
    for row in mine:
        residuals.append(Residual(
            "incident", str(row.get("id")), None, False,
            f"lane {row.get('lane')!r} is blocked until the owner closes the "
            f"incident with a record (STO-4)"))


def _remote_writes(path, conn, ticket, sources, residuals):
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
    sources.append(Source("remote_writes", "read", f"{len(pending)} open",
                          len(pending)))
    for intent in pending:
        owner = intent.ticket_key
        residuals.append(Residual(
            "remote_write", intent.intent_id,
            owner if isinstance(owner, str) else None,
            _owned(conn, owner, ticket.key),
            f"{intent.kind} for {intent.target!r} is {intent.state} (LED-4)"))


def _scope_of(lease):
    scope = getattr(lease, "scope", "") or ""
    return str(scope).replace("\\", "/").rstrip("/")


def _is_this_lane(lease, ticket):
    """A lease this lane holds: its session's, or one whose scope names the lane."""
    scope = _scope_of(lease)
    if ticket.session_id and getattr(lease, "kind", None) == "session" \
            and scope == ticket.session_id:
        return True
    lane = ticket.lane
    if not lane:
        return False
    return scope == lane or scope.endswith("/" + lane)


def _leases(path, ticket, sources, residuals):
    """This lane's leases, not everybody's (B4)."""
    if ticket.lane is None:
        sources.append(Source("leases", "not_given",
                              "the ledger names no lane for this ticket, so its "
                              "leases cannot be told from another lane's"))
        return
    try:
        held = lease_module.LeaseStore(path).held()
    except Exception as exc:
        sources.append(Source("leases", "failed", f"{type(exc).__name__}: {exc}"))
        return
    mine = [lease for lease in held if _is_this_lane(lease, ticket)]
    sources.append(Source("leases", "read",
                          f"{len(mine)} of {len(held)} held are this lane's",
                          len(mine)))
    for lease in mine:
        residuals.append(Residual(
            "lease", lease.lease_id, None, False,
            f"{lease.kind} on {lease.scope!r} is held until its owner releases "
            f"it (STO-2)"))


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
        owner = finding.owner_ticket
        residuals.append(Residual(
            "findings", finding.finding_id,
            owner if isinstance(owner, str) else None,
            _owned(conn, owner, ticket.key),
            f"{finding.source} finding still open: {finding.summary}"))


# ---------------------------------------------------------------------------
# The worktree and the remote.
# ---------------------------------------------------------------------------

def _git(repo, *args):
    try:
        run = subprocess.run(["git", "-C", str(repo), *args],
                             capture_output=True, text=True,
                             timeout=GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResidualRefused("remote_branch", "store_unreadable",
                              f"{type(exc).__name__}: {exc}") from None
    if run.returncode != 0:
        raise ResidualRefused(
            "remote_branch", "store_unreadable",
            (run.stderr or run.stdout).strip()[-300:] or f"git {args[0]} failed")
    return (run.stdout or "").strip()


def _git_ok(repo, *args):
    """(True, output) when git succeeded, (False, why) when it refused."""
    try:
        run = subprocess.run(["git", "-C", str(repo), *args],
                             capture_output=True, text=True,
                             timeout=GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if run.returncode != 0:
        return False, (run.stderr or run.stdout).strip()[-300:]
    return True, (run.stdout or "").strip()


def worktree_state(repo, branch, landed_commit=None):
    """(head, remote_sha, dirty, complete_without_the_branch).

    `branch` is the one the **ledger** names (N6), not whatever the worktree is
    on. A branch the remote no longer has is complete when the landed commit is
    already contained in the remote's head: that is a branch deleted after its
    merge, not work lost.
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
    if landed_commit is not None and not SHA.fullmatch(str(landed_commit)):
        raise ResidualRefused(
            "remote_branch", "sources_not_given",
            f"the landed commit is 40 lower-case hex, not {landed_commit!r} (N7)")
    head = _git(repo, "rev-parse", "HEAD")
    dirty = bool(_git(repo, "status", "--porcelain"))
    remote = _git(repo, "ls-remote", "origin", "refs/heads/%s" % branch)
    sha = remote.split()[0] if remote.split() else ""
    complete = False
    if not sha and landed_commit:
        ok, remote_head = _git_ok(repo, "ls-remote", "origin", "HEAD")
        tip = remote_head.split()[0] if ok and remote_head.split() else ""
        if tip:
            contained, _why = _git_ok(repo, "merge-base", "--is-ancestor",
                                      landed_commit, tip)
            complete = contained
    return head, sha, dirty, complete


def _branch(repo, ticket, landed_commit, sources, residuals, reader=None):
    if reader is None:
        if not repo:
            sources.append(Source("remote_branch", "not_given",
                                  "no worktree was given"))
            return
        reader = lambda: worktree_state(  # noqa: E731
            repo, ticket.branch, landed_commit)
    try:
        head, sha, dirty, complete = reader()
    except ResidualRefused as exc:
        # an input the caller did not give is `not_given`; a read that failed is
        # `failed`, and both refuse (CTL-2)
        sources.append(Source("remote_branch",
                              "not_given" if exc.code == "sources_not_given"
                              else "failed", exc.detail))
        return
    except Exception as exc:
        sources.append(Source("remote_branch", "failed",
                              f"{type(exc).__name__}: {exc}"))
        return
    if not SHA.fullmatch(str(head)):
        sources.append(Source("remote_branch", "failed",
                              f"the worktree's head is not a commit: {head!r}"))
        return
    sources.append(Source("remote_branch", "read",
                          f"{ticket.branch} at {sha or 'no such branch'}",
                          1))
    if dirty:
        residuals.append(Residual(
            "uncommitted_work", head, None, False,
            "the worktree holds changes that are in no commit (CLO-2)"))
    if not sha:
        if not complete:
            residuals.append(Residual(
                "unpushed_commit", head, None, False,
                f"branch {ticket.branch!r} is on no remote and the landed commit "
                f"is not on the remote's head either (CLO-2)"))
    elif sha != head:
        residuals.append(Residual(
            "unpushed_commit", head, None, False,
            f"{ticket.branch} is at {sha} on the remote and {head} here (CLO-2)"))


# ---------------------------------------------------------------------------
# The red checks and the claims that they healed.
# ---------------------------------------------------------------------------

def healed(host, repo, check, failed_run_id):
    """(run id, reason): a later green run of the same check on the same tree.

    B5: the named run must really be a failed run of that check, and the green
    run must be another run on the same tree that **started after** it. The time
    is `RunView.started_at`; `None` is unknown, and unknown is refused — a run
    that cannot say when it started cannot say it came after.
    """
    failed = host.read_run(failed_run_id)
    if getattr(failed, "status", None) != "failed":
        return None, (f"run {failed_run_id} is {getattr(failed, 'status', None)!r}"
                      f", not a failed run")
    if check not in tuple(getattr(failed, "jobs", ()) or ()):
        return None, f"run {failed_run_id} did not run {check}"
    started = getattr(failed, "started_at", None)
    if not started:
        return None, (f"run {failed_run_id} does not say when it started, so "
                      f"nothing can be shown to come after it")
    for run in host.runs_for_commit(repo, failed.sha):
        if run.run_id == failed.run_id:
            continue
        if getattr(run, "status", None) != "success":
            continue
        if check not in tuple(getattr(run, "jobs", ()) or ()):
            continue
        if getattr(run, "sha", None) != getattr(failed, "sha", None):
            continue
        later = getattr(run, "started_at", None)
        if not later or str(later) <= str(started):
            continue
        return run.run_id, None
    return None, (f"{check} failed in run {failed_run_id} and no later run of it "
                  f"passed on that tree (CLO-5)")


def _red_claims(host, repo, landed_commit):
    """Every red check of the landed commit, as (check, failed run id) (B6)."""
    claims = []
    for run in host.runs_for_commit(repo, landed_commit):
        if getattr(run, "status", None) != "failed":
            continue
        for job in tuple(getattr(run, "jobs", ()) or ()):
            claims.append((job, run.run_id))
    return claims


def _healed(host, repo, claims, landed_commit, sources, residuals):
    """Read the red checks of the landed commit, claimed or not (B6)."""
    if host is None:
        sources.append(Source("healed", "not_given",
                              "no code host was given, so the red checks of the "
                              "landed commit are not looked at"))
        return
    if not landed_commit or not SHA.fullmatch(str(landed_commit)):
        sources.append(Source("healed", "not_given",
                              "no landed commit was given, so the runs to read "
                              "are unknown"))
        return
    read = 0
    checked = set()
    try:
        for check, failed_run_id in _red_claims(host, repo, landed_commit):
            if (check, failed_run_id) in checked:
                continue
            checked.add((check, failed_run_id))
            read += 1
            run_id, why = healed(host, repo, check, failed_run_id)
            if run_id:
                continue
            residuals.append(Residual("healed_check", check, None, False, why))
    except Exception as exc:
        sources.append(Source("healed", "failed",
                              f"the runs of {landed_commit} cannot be read: "
                              f"{type(exc).__name__}: {exc}"))
        return
    for claim in claims:
        if not isinstance(claim, (list, tuple)) or len(claim) != 2:
            residuals.append(Residual(
                "healed_check", str(claim), None, False,
                f"{claim!r} is not (check, failed run id), so nothing shows it "
                f"is green (CLO-5)"))
            continue
        check, failed_run_id = claim
        if not isinstance(check, str) or not check.strip() or \
                not isinstance(failed_run_id, str) or not failed_run_id.strip():
            residuals.append(Residual(
                "healed_check", str(claim), None, False,
                f"{claim!r} does not name a check and a run, so nothing shows "
                f"it is green (CLO-5)"))
            continue
        if (check, failed_run_id) in checked:
            continue
        checked.add((check, failed_run_id))
        read += 1
        try:
            run_id, why = healed(host, repo, check, failed_run_id)
        except Exception as exc:
            residuals.append(Residual(
                "healed_check", check, None, False,
                f"{check}: the claim cannot be read ({type(exc).__name__}: "
                f"{exc}), so it is not green"))
            continue
        if run_id:
            continue
        residuals.append(Residual("healed_check", check, None, False, why))
    sources.append(Source("healed", "read", f"{read} red check(s) read", read))


# ---------------------------------------------------------------------------
# The check.
# ---------------------------------------------------------------------------

def check(conn, ticket, path, repo=None, host=None, claims=(), evidence=(),
          read_branch=None, landed_commit=None):
    """The residual set, one refusal per unowned residual.

    `ticket` must be the key the ledger holds (B2). `landed_commit` is the tree
    the closure record was issued for; the red checks and the branch read-back
    are read against it. `claims` are `(check, failed_run_id)` pairs the close
    request adds to the ones read from the host. `evidence` are `(name, path)`
    inputs the request rests on. `read_branch` is the worktree read-back: **a
    caller that will close inside one unit should make it before the unit, hand
    it in, and read it again after** (N2).
    """
    # N2: the slow git read is first and can be handed in, so a caller that wraps
    # this in its own unit has already paid for it outside
    read = read_branch
    ticket_row = ticket_of(conn, ticket)
    prepared = None
    if read is None and repo:
        try:
            prepared = worktree_state(repo, ticket_row.branch, landed_commit)
        except ResidualRefused:
            prepared = None
            # the read is reported as a failed source below, not raised here
    elif read is not None:
        try:
            prepared = read()
        except Exception:
            prepared = None
    _evidence(evidence)
    sources = []
    residuals = []
    _incidents(conn, ticket_row, sources, residuals)
    _remote_writes(path, conn, ticket_row, sources, residuals)
    _leases(path, ticket_row, sources, residuals)
    _restore(conn, sources, residuals)
    _findings(conn, ticket_row, sources, residuals)
    _branch(repo, ticket_row, landed_commit, sources, residuals,
            reader=(lambda: prepared) if prepared is not None else read)
    _healed(host, repo, claims, landed_commit, sources, residuals)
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
                  refusals=refusals, sources=tuple(sources), counts=counts)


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
    parser.add_argument("--healed", action="append", default=[],
                        metavar="CHECK=FAILED_RUN",
                        help="a check the close request claims is green again")
    parser.add_argument("--evidence", action="append", default=[],
                        metavar="NAME=PATH", help="a file the request rests on")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    claims = []
    for raw in args.healed:
        check_name, _, failed_run = raw.partition("=")
        if not check_name or not failed_run:
            parser.error("--healed wants CHECK=FAILED_RUN, got %r" % raw)
        claims.append((check_name, failed_run))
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
                       repo=args.repo, claims=claims, evidence=evidence,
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
