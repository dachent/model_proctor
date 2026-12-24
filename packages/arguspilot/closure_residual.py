#!/usr/bin/env python3
"""closure_residual — the residual set as the stores hold it (CLO-2, CLO-3, CLO-5).

A close is refused while anything is outstanding, and the set of outstanding
things is **read from the stores**, never taken from the closer's list (CLO-3
R11). Every source is read through the module that owns it, and each source is
`read`, `failed` or `not_given`:

| source | read through | a residual is |
|---|---|---|
| open incidents | `incidents_store.open_incidents` | one incident, closed with an owner's record |
| unsettled remote writes | `RemoteWriter.pending` (LED-4) | one intent still INTENDED, WRITTEN or OUTCOME_UNKNOWN |
| held leases | `LeaseStore.held` (STO-2) | one lease still held |
| an unaccepted restore | `resume.unaccepted_restore` (LED-1) | the drill id |
| the lane's remote branch | `git ls-remote origin <branch>` (CLO-2) | the last commit is not on the remote |
| healed checks | `CodeHost.read_run` / `runs_for_commit` (CLO-5) | a claim that a red check is now green without a new run on the same tree |
| open findings | `closure_store.open_findings` (CLO-3) | a finding with no open owning ticket |

**One refusal per unowned residual.** A residual is owned only when it names a
ticket that exists and is not `DONE`; an incident, a lease, an unaccepted
restore, an unpushed commit and an unhealed claim name no such ticket, so each
one refuses the close on its own. A finding closed by the lead with a reason is
not a residual at all (CLO-3 R24).

**Counts (CTL-2).** `found`, `read` and `failed` are counted over the sources; a
source that could not be read makes `read < found`, and the check refuses with
the counts. A source that was **not given** is not a pass either: a check that
cannot read the run history or the remote branch cannot certify the set, so it
refuses and says which source it did not read.

`CodeHost` and the tracker have no implementation in this tree yet (S-PLN and S5
own them), so the healed leg runs only for a claim the caller passes and the
remote branch is read with git, which is the one read-back both a lane and the
governor can make.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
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
                  "unpushed_commit", "healed_check")
GIT_TIMEOUT = 120

CODES = (
    "store_unreadable",
    "sources_incomplete",
    "sources_not_given",
    "residual_unowned",
)


class ResidualRefused(RuntimeError):
    """A documented refusal: the residual set cannot be read or cannot be certified."""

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
    """One source of the residual set, as it was read."""

    name: str
    state: str
    detail: str = ""
    found: int = 0

    def as_dict(self):
        return {"name": self.name, "state": self.state, "detail": self.detail,
                "found": self.found}


class Residual(NamedTuple):
    """One outstanding thing, and whether an open ticket owns it."""

    kind: str
    what: str
    owner: str = None
    owned: bool = False
    detail: str = ""

    def as_dict(self):
        return {"kind": self.kind, "what": self.what, "owner": self.owner,
                "owned": self.owned, "detail": self.detail}


class Result(NamedTuple):
    """The set, the refusals it produces, the sources and their counts."""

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


def _counts(sources):
    found = sum(1 for one in sources if one.state in ("read", "failed"))
    read = sum(1 for one in sources if one.state == "read")
    failed = sum(1 for one in sources if one.state == "failed")
    return {"found": found, "read": read, "failed": failed}


def _ticket_open(conn, key):
    """True when a ticket of that key exists and is not DONE; else False."""
    if not isinstance(key, str) or not key.strip():
        return False
    try:
        row = conn.execute("SELECT state FROM tickets WHERE key=?",
                           (key,)).fetchone()
    except sqlite3.Error as exc:
        raise ResidualRefused("tickets", "store_unreadable",
                              f"{type(exc).__name__}: {exc}") from None
    if row is None:
        return False
    return row["state"] != "DONE"


# ---------------------------------------------------------------------------
# The sources.
# ---------------------------------------------------------------------------

def _incidents(conn, sources, residuals):
    try:
        rows = incidents_store.open_incidents(conn)
    except Exception as exc:
        sources.append(Source("incidents", "failed",
                              f"{type(exc).__name__}: {exc}"))
        return
    sources.append(Source("incidents", "read", f"{len(rows)} open", len(rows)))
    for row in rows:
        residuals.append(Residual(
            "incident", str(row.get("id")), None, False,
            f"lane {row.get('lane')!r} is blocked until the owner closes the "
            f"incident with a record (STO-4)"))


def _remote_writes(path, conn, sources, residuals):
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
            _ticket_open(conn, owner),
            f"{intent.kind} for {intent.target!r} is {intent.state} (LED-4)"))


def _leases(path, sources, residuals):
    try:
        held = lease_module.LeaseStore(path).held()
    except Exception as exc:
        sources.append(Source("leases", "failed", f"{type(exc).__name__}: {exc}"))
        return
    sources.append(Source("leases", "read", f"{len(held)} held", len(held)))
    for lease in held:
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
        open_findings = store.open_findings(conn, ticket)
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
            _ticket_open(conn, owner),
            f"{finding.source} finding still open: {finding.summary}"))


def _git(repo, *args):
    try:
        run = subprocess.run(["git", "-C", str(repo), *args],
                             capture_output=True, text=True,
                             timeout=GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResidualRefused("remote_branch", "store_unreadable",
                              f"{type(exc).__name__}: {exc}") from None
    if run.returncode != 0:
        raise ResidualRefused("remote_branch", "store_unreadable",
                              (run.stderr or run.stdout).strip()[-300:] or
                              f"git {args[0]} failed")
    return (run.stdout or "").strip()


def remote_branch(repo):
    """(head, branch, the remote's sha) — the read-back CLO-2 asks for.

    One `git status --branch` gives the commit and the branch (two processes a
    check at most), and `git ls-remote` asks the **remote** what it holds: a
    local tracking ref is what the last fetch saw, not what the remote has.
    """
    if not repo:
        raise ResidualRefused("remote_branch", "sources_not_given",
                              "the lane's worktree was not given, so its remote "
                              "branch cannot be read back")
    head, branch = "", ""
    for line in _git(repo, "status", "--porcelain=v2", "--branch").splitlines():
        if line.startswith("# branch.oid "):
            head = line.split()[2]
        elif line.startswith("# branch.head "):
            branch = line.split()[2]
    if not head:
        raise ResidualRefused("remote_branch", "store_unreadable",
                              "the worktree does not say which commit it is on")
    if branch == "(detached)":
        return head, "HEAD", ""
    remote = _git(repo, "ls-remote", "origin", "refs/heads/%s" % branch)
    sha = remote.split()[0] if remote.split() else ""
    return head, branch, sha


def _remote_branch(repo, sources, residuals, reader=None):
    if reader is None:
        if not repo:
            sources.append(Source("remote_branch", "not_given",
                                  "no worktree was given"))
            return
        reader = lambda: remote_branch(repo)  # noqa: E731
    try:
        head, branch, sha = reader()
    except ResidualRefused as exc:
        sources.append(Source("remote_branch", "failed", exc.detail))
        return
    except Exception as exc:
        sources.append(Source("remote_branch", "failed",
                              f"{type(exc).__name__}: {exc}"))
        return
    sources.append(Source("remote_branch", "read",
                          f"{branch} at {sha or 'no such branch'}", 1))
    if not sha:
        residuals.append(Residual(
            "unpushed_commit", head, None, False,
            f"branch {branch!r} is on no remote, so the lane's work is not "
            f"anywhere but this disk (CLO-2)"))
    elif sha != head:
        residuals.append(Residual(
            "unpushed_commit", head, None, False,
            f"{branch} is at {sha} on the remote and {head} here (CLO-2)"))


def healed(host, repo, check, failed_run_id):
    """(True, run id) when the same check re-ran to success on the same tree.

    CLO-5: "fixed" or "green" counts only when the exact failing check re-runs
    to pass **on the same tree**; a later run on another tree is another tree's
    result and proves nothing about the one that failed.
    """
    failed = host.read_run(failed_run_id)
    for run in host.runs_for_commit(repo, failed.sha):
        if run.run_id == failed.run_id:
            continue
        if getattr(run, "status", None) != "success":
            continue
        if check in tuple(getattr(run, "jobs", ()) or ()):
            return True, run.run_id
    return False, None


def _healed(host, repo, claims, sources, residuals):
    if not claims:
        return
    if host is None:
        sources.append(Source("healed", "not_given",
                              "a heal was claimed and no code host was given"))
        return
    read = 0
    for check, failed_run_id in claims:
        try:
            ok, run_id = healed(host, repo, check, failed_run_id)
        except Exception as exc:
            sources.append(Source("healed", "failed",
                                  f"{check}: {type(exc).__name__}: {exc}"))
            return
        read += 1
        if ok:
            continue
        residuals.append(Residual(
            "healed_check", check, None, False,
            f"{check} failed in run {failed_run_id} and no new run of it "
            f"passed on that tree (CLO-5)"))
    sources.append(Source("healed", "read", f"{read} claim(s) checked", read))


# ---------------------------------------------------------------------------
# The check.
# ---------------------------------------------------------------------------

def check(conn, ticket, path, repo=None, host=None, claims=(), evidence=(),
          read_branch=None):
    """The residual set, one refusal per unowned residual.

    `claims` are `(check, failed_run_id)` pairs the close request claims are
    now green; `evidence` are `(name, path)` inputs the request rests on, read
    through `gate_base` (one unreadable file among readable ones refuses with
    the counts). `read_branch` is the remote read-back; by default it is
    `remote_branch(repo)`, and a caller that has already made that read hands
    its `(head, branch, remote_sha)` in. A source that failed or was not given
    raises `ResidualRefused` with the source counts; the residuals themselves
    are returned with one refusal each for those no open ticket owns.
    """
    if not isinstance(ticket, str) or not ticket.strip():
        raise ResidualRefused("check", "sources_not_given",
                              "a ticket is required")
    _evidence(evidence)
    sources = []
    residuals = []
    _incidents(conn, sources, residuals)
    _remote_writes(path, conn, sources, residuals)
    _leases(path, sources, residuals)
    _restore(conn, sources, residuals)
    _findings(conn, ticket, sources, residuals)
    _remote_branch(repo, sources, residuals, reader=read_branch)
    _healed(host, repo, claims, sources, residuals)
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
         f"{one.kind} {one.what!r} has no open owning ticket: {one.detail}")
        for one in residuals if not one.owned)
    return Result(ticket=ticket, residuals=tuple(residuals),
                  refusals=refusals, sources=tuple(sources), counts=counts)


def _evidence(evidence):
    """The request's own file inputs, through the one input reader (CTL-2)."""
    sources = [gate_base.Source(name, str(path), kind="json-object")
               for name, path in evidence or ()]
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
                       repo=args.repo, claims=claims, evidence=evidence)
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
