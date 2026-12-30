#!/usr/bin/env python3
"""The residual set as the stores hold it (CLO-2, CLO-3, CLO-5; CTL-2).

Every source is a real store in a temporary directory; the two reads that need
something outside the database — the ticket's branch at the remote and the red
checks of the landed commit — are a temporary git repository with a bare origin
and a small code-host double (`core/tests/adapter_doubles.py` has no host that can
be told "a later run passed on that tree", so the double lives here).

What is proved, and by which test:

  * `Ticket.*` — the key the ledger holds, in its own letters: another case or an
    unknown key is `ticket_unknown`, never a clean set (B2).
  * `Residual.*` — the set is read from the stores; the closing ticket owns
    nothing (B1); a closed finding with a reason holds nothing; an incident or a
    lease of another lane is not this close's business, and one whose lane the
    ledger cannot name refuses as `not_given` (B4).
  * `Unpushed.*` — the read-back is the remote's commit and the **ledger's**
    branch, not the worktree's; uncommitted work is its own residual; a branch
    deleted after its merge is complete when the landed commit is on the remote
    (N6).
  * `Healed.*` — the red checks of the landed commit are read whether somebody
    claims them or not, and a heal needs another run of the same check, green, on
    the same tree, **started after** the failed one (B5, B6).
  * `Counts.*` — a store that cannot be read refuses with found/read/failed, a
    source that was not given refuses, and one readable evidence file among
    unreadable ones fails with the counts (CTL-2).
  * `Shapes.*` — wrong shapes are one typed refusal each, and one bad claim does
    not stop the others.
  * `Cli.*`, `Ordinary.*` — the same answers through the shipped entry point, and
    the normal way with real stores.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for path in (ROOT / "core", ROOT / "packages" / "arguspilot"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import closure_residual  # noqa: E402
import closure_store  # noqa: E402
import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import lease_store as lease_mod  # noqa: E402
import state_schema  # noqa: E402

NOW = "2026-12-24T08:00:00Z"
TICKET = contract_suite.SEED_TICKET
OTHER = "PROJ-2"
UNKNOWN = "PROJ-404"
LANE = "S6-A"
SESSION = "S-1"
BRANCH = "step/S6-A"
LANDED = "c" * 40
HEAD = "a" * 40
_SEEDED = {}


def seeded_store():
    if "path" not in _SEEDED:
        directory = Path(tempfile.mkdtemp(prefix="bvh-residual-tpl-"))
        _SEEDED["directory"] = directory
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "control.db"
        bootstrap = ledger_mod.Ledger.create(path, at=NOW)
        try:
            contract_suite.seed(bootstrap)
            state_schema.set_incidents_source(bootstrap.connection(), "control.db")
        finally:
            bootstrap.close()
        _SEEDED["path"] = path
    return _SEEDED["path"]


def run_in(cwd, script, *args):
    """The shipped module with no stand-in: default environment, this cwd."""
    return subprocess.run(
        [sys.executable,
         str(ROOT / "packages" / "arguspilot" / script), *args],
        cwd=str(cwd), capture_output=True, text=True, timeout=240)


def git(where, *args):
    run = subprocess.run(["git", "-C", str(where), *args],
                         capture_output=True, text=True, timeout=120)
    if run.returncode != 0:
        raise AssertionError("git %s: %s" % (args, run.stderr))
    return run.stdout.strip()


_TEMPLATE = {}


def own_user(repo, email="dev@example.invalid"):
    """A fixture repository's own user, in its own config.

    The runner has no git identity, so every repository this file builds carries
    one (the lead's repair); nothing here depends on the caller's git config.
    """
    git(repo, "config", "user.email", email)
    git(repo, "config", "user.name", "dev")
    return repo


def git_template():
    """One bare origin and one pushed worktree per process; copied per test."""
    if "dir" in _TEMPLATE:
        return _TEMPLATE["dir"]
    directory = Path(tempfile.mkdtemp(prefix="bvh-residual-git-"))
    _TEMPLATE["dir"] = directory
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    origin = directory / "origin.git"
    work = directory / "work"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)],
                   check=True, timeout=120)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)],
                   check=True, timeout=120)
    own_user(work)
    git(work, "remote", "add", "origin", str(origin))
    git(work, "commit", "-q", "-m", "the lane's commit", "--allow-empty")
    git(work, "push", "-q", "-u", "origin", "main")
    return directory


class Runs:
    """A code host that answers the two calls the red-check leg makes."""

    def __init__(self, *runs):
        self.runs = {run.run_id: run for run in runs}

    def read_run(self, run_id):
        if run_id not in self.runs:
            raise ifc.InterfaceRefused("CodeHost", "read_run",
                                       ifc.KEY_LOOKUP_MISSING, run_id)
        return self.runs[run_id]

    def runs_for_commit(self, repo, sha):
        return [run for run in self.runs.values() if run.sha == sha]


def view(run_id, sha, status, jobs=(), started_at=None):
    """One run, with the started_at S-PLN-A adds to the frozen interface."""
    run = ifc.RunView(run_id, sha, status, jobs=tuple(jobs))
    object.__setattr__(run, "started_at", started_at)
    return run


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="bvh-residual-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "control.db"
        shutil.copyfile(seeded_store(), self.path)
        self.ledger = ledger_mod.Ledger.open(self.path)
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()
        self.store = closure_store.ClosureStore(self.ledger)
        self._repo = None
        self.prepare()

    # -- fixtures ---------------------------------------------------------
    def prepare(self, branch=BRANCH, lane=LANE, session=SESSION):
        """The ledger's own facts about the ticket: its branch and its lane.

        Written through `Ledger.bind_run` — the one producer of `runs.session_id`
        and `tickets.branch` (the lead's round-2 decision) — and a slot lease for
        the session, which the ledger has no call for.
        """
        self.ledger.open_run(self.conn, "RUN-1", TICKET, at=NOW)
        self.ledger.bind_run(self.conn, "RUN-1", session or "S-1", branch, 1,
                             at=NOW)
        if lane is not None:
            self.conn.execute(
                "INSERT INTO slot_leases(id, lane, session_id, taken_at, state) "
                "VALUES('SLOT-1', ?, ?, ?, 'held')",
                (lane, session or "S-1", NOW))

    @property
    def repo(self):
        if self._repo is None:
            self._repo = self.pushed_repo()
        return self._repo

    def runs_of(self, sha):
        """A green run of that very tree, handed in (N3, L4)."""
        return lambda: [view("RUN-OK", sha, "success", ("suites",), NOW)]

    def pushed_repo(self, branch="main"):
        template = git_template()
        target = self.dir / "work"
        shutil.copytree(template / "origin.git", self.dir / "origin.git")
        shutil.copytree(template / "work", target)
        git(target, "remote", "set-url", "origin",
            str(self.dir / "origin.git"))
        return target

    def finding(self, finding_id="F-1", owner=None, ticket=TICKET,
                source="runner"):
        return self.store.record_finding(
            self.conn, finding_id, ticket, source, "the suite is red",
            owner_ticket=owner, at=NOW)

    def incident(self, incident_id="I-1", lane=LANE):
        self.conn.execute(
            "INSERT INTO incidents(id, lane, target, rules, status, opened_at) "
            "VALUES(?, ?, 'the target', 'STO-4', 'open', ?)",
            (incident_id, lane, NOW))

    def intent(self, intent_id="W-1", ticket_key=None, state="INTENDED"):
        self.conn.execute(
            "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
            "target, key_placement, ticket_key, body_hash, created_by, "
            "created_at) VALUES(?, ?, 'comment', ?, 'PROJ-1', 'body', ?, 'h', "
            "'lane', ?)",
            (intent_id, "bvh:" + intent_id, state, ticket_key, NOW))

    def lease(self, scope=SESSION, kind="session"):
        return lease_mod.LeaseStore(self.path).acquire(
            kind, scope, "lane-owner", ttl_seconds=600, tmp_dir=str(self.dir))

    def restore(self, drill="DR-1"):
        self.conn.execute(
            "INSERT INTO restore_drills(id, at, outcome) VALUES(?, ?, 'passed')",
            (drill, NOW))
        self.ledger.append(self.conn, ifc.Event(
            event_id="restore:%s" % drill, kind="restore",
            entity_type="restore_drill", entity_id=drill, at=NOW,
            payload={"outcome": "passed"}), 0)

    def check(self, **overrides):
        values = dict(conn=self.conn, ticket=TICKET, path=self.path,
                      landed_commit=LANDED,
                      read_branch=lambda: (HEAD, HEAD, False, True),
                      read_runs=lambda: [view("RUN-OK", LANDED, "success",
                                              ("suites",), NOW)])
        values.update(overrides)
        return closure_residual.check(**values)

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(closure_residual.ResidualRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class Ticket(Base):
    def test_the_key_the_ledger_holds_is_the_only_one(self):
        exc = self.assertRefused("ticket_unknown", self.check, ticket="proj-1")
        self.assertIn("in its own letters", str(exc))

    def test_an_unknown_ticket_is_refused_not_certified(self):
        self.assertRefused("ticket_unknown", self.check, ticket=UNKNOWN)
        self.assertRefused("ticket_unknown", self.check, ticket="")

    def test_a_ticket_with_no_lane_refuses_the_lane_sources(self):
        self.conn.execute("DELETE FROM slot_leases")
        exc = self.assertRefused("sources_not_given", self.check)
        self.assertIn("incidents", str(exc))
        self.assertIn("leases", str(exc))


class Residual(Base):
    def test_an_unowned_residual_refuses_close(self):
        self.finding("F-1", owner=UNKNOWN)
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual([(one.kind, one.what) for one in result.residuals],
                         [("findings", "F-1")])
        self.assertEqual([code for code, _detail in result.refusals],
                         ["residual_unowned"])

    def test_the_closing_ticket_owns_nothing(self):
        # B1: a finding and a write of this very ticket are exactly what the
        # close must refuse
        self.finding("F-1", owner=TICKET)
        self.intent("W-1", ticket_key=TICKET, state="OUTCOME_UNKNOWN")
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual(sorted(one.kind for one in result.residuals),
                         ["findings", "remote_write"])
        self.assertFalse(any(one.owned for one in result.residuals))
        self.assertEqual([code for code, _detail in result.refusals],
                         ["residual_unowned", "residual_unowned"])

    def test_another_open_ticket_owns_a_residual(self):
        self.conn.execute(
            "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
            "VALUES(?, 'the fixing ticket', 'CODING', 't', 't')", (OTHER,))
        self.finding("F-1", owner=OTHER)
        result = self.check()
        self.assertTrue(result.usable, result.refusals)
        self.assertTrue(result.residuals[0].owned)

    def test_a_residual_owned_by_a_done_ticket_refuses(self):
        self.conn.execute(
            "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
            "VALUES('PROJ-3', 'a closed ticket', 'DONE', 't', 't')")
        self.finding("F-1", owner="PROJ-3")
        result = self.check()
        self.assertFalse(result.usable)
        self.assertFalse(result.residuals[0].owned)

    def test_a_finding_for_another_ticket_is_not_in_this_set(self):
        self.finding("F-9", owner=UNKNOWN, ticket=OTHER)
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_a_closed_finding_with_a_reason_holds_nothing(self):
        # r35: only a council finding is closed by a reason, so that is the one
        # this node closes; a runner finding stays open and holds (its own node)
        self.finding("C-1", owner=None, source="council")
        self.store.close_finding(self.conn, "C-1", "lead",
                                 "not a defect; accepted", expected_revision=1)
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_an_incident_of_this_lane_blocks_the_close(self):
        self.incident()
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual(result.residuals[0].kind, "incident")
        self.assertIn(LANE, result.residuals[0].detail)

    def test_an_incident_of_another_lane_is_not_this_close_s_business(self):
        self.incident(lane="other")
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_an_incident_whose_lane_is_unknown_counts(self):
        self.incident(lane="")
        result = self.check()
        self.assertEqual([one.kind for one in result.residuals], ["incident"])

    def test_a_held_lease_of_this_session_refuses_close(self):
        self.lease()
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals], ["lease"])

    def test_a_held_lease_of_another_lane_does_not(self):
        self.lease(scope="another-lane")
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_an_unaccepted_restore_refuses_close(self):
        self.restore()
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual([(one.kind, one.what) for one in result.residuals],
                         [("restore", "DR-1")])

    def test_an_unsettled_write_with_no_ticket_refuses(self):
        self.intent("W-1", ticket_key=None)
        result = self.check()
        self.assertFalse(result.usable)
        self.assertFalse(result.residuals[0].owned)


class Unpushed(Base):
    def real(self, branch):
        """The ledger names `branch`; the worktree has it pushed to origin."""
        git_cmd = ["-C", str(self.repo)]
        subprocess.run(["git", *git_cmd, "checkout", "-q", "-b", branch],
                       check=True, capture_output=True, timeout=120)
        subprocess.run(["git", *git_cmd, "push", "-q", "-u", "origin", branch],
                       check=True, capture_output=True, timeout=120)
        self.conn.execute("UPDATE tickets SET branch=? WHERE key=?",
                          (branch, TICKET))
        return git(self.repo, "rev-parse", "HEAD")

    def test_a_lane_with_an_unpushed_last_commit_is_not_complete(self):
        self.real(BRANCH)
        (self.repo / "second.txt").write_text("more\n", encoding="utf-8")
        git(self.repo, "add", "second.txt")
        git(self.repo, "commit", "-q", "-m", "a commit no remote has")
        result = self.check(read_branch=lambda: (HEAD, "b" * 40, False, False))
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["unpushed_commit"])
        self.assertIn("is at", result.residuals[0].detail)

    def test_the_pushed_twin_has_no_residual(self):
        head = self.real(BRANCH)
        result = self.check(repo=self.repo, read_branch=None,
                            landed_commit=head,
                            read_runs=self.runs_of(head))
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)
        sources = {one.name: one for one in result.sources}
        self.assertEqual(sources["remote_branch"].state, "read")
        self.assertIn(BRANCH, sources["remote_branch"].detail)

    def test_uncommitted_work_is_a_residual(self):
        head = self.real(BRANCH)
        (self.repo / "scratch.txt").write_text("not committed\n", encoding="utf-8")
        result = self.check(repo=self.repo, read_branch=None,
                            landed_commit=head,
                            read_runs=self.runs_of(head))
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["uncommitted_work"])

    def test_a_branch_gone_before_its_commit_landed_refuses(self):
        result = self.check(read_branch=lambda: (HEAD, "", False, False))
        self.assertEqual([one.kind for one in result.residuals],
                         ["unpushed_commit"])
        self.assertIn("does not contain", result.residuals[0].detail)

    def test_a_landed_commit_we_do_not_have_is_cannot_tell(self):
        # B3: git has no object for the landed commit, so the question cannot be
        # answered; a failed source with the reason, never "not contained"
        self.real(BRANCH)
        exc = self.assertRefused("sources_incomplete", self.check,
                                 repo=self.repo, read_branch=None,
                                 landed_commit="e" * 40)
        self.assertIn("cannot tell", str(exc))

    def test_the_read_back_is_the_ledger_s_branch_not_the_worktree_s(self):
        head = self.real(BRANCH)
        # main moves on, so the worktree's HEAD is no longer the branch's head:
        # a read of HEAD would answer a question nobody asked
        git(self.repo, "checkout", "-q", "main")
        (self.repo / "later.txt").write_text("later\n", encoding="utf-8")
        git(self.repo, "add", "later.txt")
        git(self.repo, "commit", "-q", "-m", "main moves on")
        result = self.check(repo=self.repo, read_branch=None,
                            landed_commit=head,
                            read_runs=self.runs_of(head))
        self.assertTrue(result.usable, result.refusals)   # still reads BRANCH
        sources = {one.name: one for one in result.sources}
        self.assertIn(BRANCH, sources["remote_branch"].detail)

    def test_a_landed_commit_that_is_not_a_commit_is_refused(self):
        head = self.real(BRANCH)
        exc = self.assertRefused("sources_not_given", self.check,
                                 repo=self.repo, read_branch=None,
                                 landed_commit="not-a-commit")
        self.assertIn("40 lower-case hex", str(exc))
        self.assertIn("40 lower-case hex", str(exc))


class Healed(Base):
    def runs(self, *runs):
        return lambda: list(runs)

    def test_a_red_check_of_the_landed_commit_is_read_without_a_claim(self):
        result = self.check(read_runs=self.runs(
            view("RUN-RED", LANDED, "failure", ("suites",), NOW)))
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])

    def test_a_later_green_run_on_the_same_tree_heals_it(self):
        result = self.check(read_runs=self.runs(
            view("RUN-RED", LANDED, "failure", ("suites",), NOW),
            view("RUN-GREEN", LANDED, "success", ("suites",),
                 "2026-12-24T09:00:00Z")))
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_an_earlier_green_run_does_not_heal_a_later_failure(self):
        result = self.check(read_runs=self.runs(
            view("RUN-GREEN", LANDED, "success", ("suites",),
                 "2026-12-24T07:00:00Z"),
            view("RUN-RED", LANDED, "failure", ("suites",), NOW)))
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])
        self.assertIn("no later green run", result.residuals[0].detail)

    def test_a_green_run_of_another_check_does_not_heal(self):
        result = self.check(read_runs=self.runs(
            view("RUN-RED", LANDED, "failure", ("suites",), NOW),
            view("RUN-GREEN", LANDED, "success", ("lint",),
                 "2026-12-24T09:00:00Z")))
        self.assertEqual(result.residuals[0].kind, "healed_check")

    def test_a_run_that_does_not_say_when_it_started_heals_nothing(self):
        result = self.check(read_runs=self.runs(
            view("RUN-RED", LANDED, "failure", ("suites",), None),
            view("RUN-GREEN", LANDED, "success", ("suites",), None)))
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])
        self.assertIn("does not say when it started",
                      result.residuals[0].detail)

    def test_a_claim_on_a_green_run_is_refused(self):
        result = self.check(
            read_runs=self.runs(view("RUN-GREEN", LANDED, "success",
                                     ("suites",), NOW)),
            claims=(("suites", "RUN-GREEN"),))
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])
        self.assertIn("not a red run", result.residuals[0].detail)

    def test_a_claim_on_a_check_the_run_did_not_run_is_refused(self):
        result = self.check(
            read_runs=self.runs(view("RUN-RED", LANDED, "failure",
                                     ("lint",), NOW)),
            claims=(("suites", "RUN-RED"),))
        details = " ".join(one.detail for one in result.residuals)
        self.assertIn("did not run suites", details)

    def test_without_a_host_the_source_is_not_given(self):
        exc = self.assertRefused("sources_not_given", self.check,
                                 read_runs=None, host=None)
        self.assertIn("runs", str(exc))


class Counts(Base):
    def test_an_unreadable_store_refuses_with_the_counts(self):
        state_schema.set_incidents_source(self.conn, "unmigrated")
        exc = self.assertRefused("sources_incomplete", self.check)
        self.assertEqual(exc.counts["failed"], 1)
        self.assertEqual(exc.counts["read"], exc.counts["found"] - 1)
        self.assertIn("incidents", str(exc))

    def test_a_source_not_given_is_not_a_pass(self):
        exc = self.assertRefused("sources_not_given", self.check, repo=None,
                                 read_branch=None)
        self.assertIn("remote_branch", str(exc))
        self.assertEqual(exc.counts["failed"], 0)

    def test_one_readable_file_among_unreadable_ones_fails_with_the_counts(self):
        good = self.dir / "review.json"
        good.write_text('{"ok": true}', encoding="utf-8")
        bad = self.dir / "ci.json"
        bad.write_bytes(b"\xff\xfe not utf-8")
        from gate_base import InputRefused
        with self.assertRaises(InputRefused) as caught:
            self.check(evidence=(("review", good), ("ci", bad)))
        self.assertEqual(caught.exception.code, "inputs_incomplete")
        self.assertEqual(caught.exception.counts["found"], 2)
        self.assertEqual(caught.exception.counts["read"], 1)
        self.assertEqual(caught.exception.counts["failed"], 1)

    def test_the_readable_twin_passes(self):
        good = self.dir / "review.json"
        good.write_text('{"ok": true}', encoding="utf-8")
        other = self.dir / "ci.json"
        other.write_text('{"green": true}', encoding="utf-8")
        result = self.check(evidence=(("review", good), ("ci", other)))
        self.assertTrue(result.usable)


class Shapes(Base):
    def test_a_claim_that_is_not_a_pair_is_a_named_residual(self):
        result = self.check(claims=(("only-one",),))
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])
        self.assertIn("is not (check, failed run id)",
                      result.residuals[0].detail)

    def test_an_evidence_entry_that_is_not_a_pair_is_refused(self):
        exc = self.assertRefused("sources_not_given", self.check,
                                 evidence=(("only-a-name",),))
        self.assertIn("is (name, path)", str(exc))

    def test_a_number_is_not_a_worktree(self):
        self.assertRefused("sources_not_given", self.check, repo=7,
                           read_branch=None)

    def test_a_number_is_not_a_ticket(self):
        self.assertRefused("ticket_unknown", self.check, ticket=7)


class Cli(Base):
    def setUp(self):
        super().setUp()
        self.conn.execute("UPDATE tickets SET branch='main' WHERE key=?", (TICKET,))
        self.landed = git(self.repo, "rev-parse", "HEAD")

    def run_check(self, *args):
        from _support import run_module
        return run_module("closure_residual.py", "--db", str(self.path), *args)

    def test_the_cli_refuses_and_names_the_source_it_has_no_host_for(self):
        # B6: without a code host the red checks are `not_given`, and not_given
        # is neither green nor red, so the CLI refuses and says which source
        self.finding("F-1", owner=UNKNOWN)
        done = self.run_check("--ticket", TICKET, "--landed-commit", self.landed,
                              "--repo", str(self.repo))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "sources_not_given")
        self.assertIn("runs", body["detail"])

    def test_the_cli_refuses_an_unknown_ticket(self):
        done = self.run_check("--ticket", UNKNOWN, "--landed-commit", self.landed,
                              "--repo", str(self.repo))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "ticket_unknown")

    def test_the_cli_prints_the_counts_of_an_unreadable_evidence_file(self):
        good = self.dir / "review.json"
        good.write_text('{"ok": true}', encoding="utf-8")
        bad = self.dir / "ci.json"
        bad.write_bytes(b"\xff\xfe not utf-8")
        done = self.run_check("--ticket", TICKET, "--landed-commit", self.landed,
                              "--repo", str(self.repo),
                              "--evidence", "review=" + str(good),
                              "--evidence", "ci=" + str(bad))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["code"], "inputs_incomplete")
        self.assertEqual(body["counts"],
                         {"found": 2, "read": 1, "failed": 1, "skipped": 0})

    def test_the_cli_refuses_a_store_that_is_not_a_database(self):
        broken = self.dir / "broken.db"
        broken.write_text("not a control.db", encoding="utf-8")
        from _support import run_module
        done = run_module("closure_residual.py", "--db", str(broken),
                          "--ticket", TICKET, "--repo", str(self.repo))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)

    def test_the_cli_reads_a_relative_path(self):
        done = run_in(self.dir, "closure_residual.py", "--db", "control.db",
                      "--ticket", TICKET, "--landed-commit", self.landed,
                      "--repo", str(self.repo))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "sources_not_given")


class Ordinary(Base):
    def test_the_normal_way(self):
        result = self.check()
        self.assertTrue(result.usable, result.refusals)
        self.assertEqual(result.residuals, ())
        self.assertEqual(result.counts["failed"], 0)
        self.assertEqual([one.state for one in result.sources],
                         ["read"] * len(result.sources))

    def test_the_same_check_twice_gives_the_same_set(self):
        self.finding("F-1", owner=UNKNOWN)
        first = self.check()
        second = self.check()
        self.assertEqual(first.as_dict(), second.as_dict())


if __name__ == "__main__":
    unittest.main()


class Words(Base):
    """Green is one word from core; every other word is not green (B1)."""

    def test_the_hosts_red_word_is_read(self):
        result = self.check(read_runs=lambda: [
            view("RUN-1", LANDED, "failure", ("suites",), NOW)])
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])

    def test_the_old_word_failed_is_not_red_any_more(self):
        result = self.check(read_runs=lambda: [
            view("RUN-1", LANDED, "failed", ("suites",), NOW)])
        self.assertEqual([one.kind for one in result.residuals],
                         ["run_not_green"])
        self.assertIn("neither", result.residuals[0].detail)

    def test_a_word_nobody_knows_is_not_green(self):
        for word in ("timed_out", "cancelled", "running", "unknown", "SUCCESS"):
            result = self.check(read_runs=lambda w=word: [
                view("RUN-1", LANDED, w, ("suites",), NOW)])
            self.assertFalse(result.usable, word)
            self.assertEqual([one.kind for one in result.residuals],
                             ["run_not_green"], word)

    def test_a_green_run_with_no_job_certifies_nothing(self):
        result = self.check(read_runs=lambda: [
            view("RUN-1", LANDED, "success", (), NOW)])
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["run_not_green"])

    def test_a_red_run_with_no_job_is_not_a_clean_one(self):
        result = self.check(read_runs=lambda: [
            view("RUN-1", LANDED, "failure", (), NOW)])
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["run_not_green"])

    def test_a_landed_commit_with_no_run_is_not_given(self):
        exc = self.assertRefused("sources_not_given", self.check,
                                 read_runs=lambda: [])
        self.assertIn("no run of", str(exc))


class Leases(Base):
    """A lease is this lane's by scope **or** owner (B5)."""

    def test_a_suite_lease_owned_by_the_session_refuses_close(self):
        self.lease(scope="a-suite-folder", kind="suite")
        self.conn.execute("UPDATE leases SET owner_id='S-1'")
        result = self.check()
        self.assertEqual([one.kind for one in result.residuals], ["lease"])

    def test_a_ci_lease_owned_by_the_lane_refuses_close(self):
        self.lease(scope="a-pipeline", kind="ci")
        self.conn.execute("UPDATE leases SET owner_id=?", (LANE,))
        result = self.check()
        self.assertEqual([one.kind for one in result.residuals], ["lease"])

    def test_a_session_in_other_letters_is_the_same_session(self):
        result = self.check(read_branch=lambda: (HEAD, HEAD, False, True))
        self.assertTrue(result.usable)
        self.lease(scope="s-1", kind="session")
        result = self.check()
        self.assertEqual([one.kind for one in result.residuals], ["lease"])

    def test_another_lane_s_lease_with_its_own_owner_does_not(self):
        self.lease(scope="another-lane", kind="suite")
        self.conn.execute("UPDATE leases SET owner_id='another-owner'")
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)


class LatestRun(Base):
    def test_a_latest_run_without_a_session_never_borrows_an_older_lane(self):
        # run 1 has the lane's session; run 2 (the latest) has none
        self.ledger.open_run(self.conn, "RUN-2", TICKET, attempt_no=2, at=NOW)
        exc = self.assertRefused("sources_not_given", self.check)
        self.assertIn("incidents", str(exc))
        self.assertIn("leases", str(exc))


class Reads(Base):
    """N2 and N7: two names for the repo, and each read made once."""

    def test_the_host_is_asked_for_the_repository_it_is_named(self):
        asked = []

        class Host(Runs):
            def runs_for_commit(self, repo, sha):
                asked.append((repo, sha))
                return []

        exc = self.assertRefused("sources_not_given", self.check, host=Host(),
                                 read_runs=None, run_repo="owner/name")
        self.assertEqual(asked, [("owner/name", LANDED)])
        self.assertIn("no run of", str(exc))

    def test_the_branch_read_is_made_once(self):
        calls = []

        def reader():
            calls.append(1)
            return (HEAD, HEAD, False, False)

        self.check(read_branch=reader)
        self.assertEqual(len(calls), 1)


class Landed(Base):
    """L1, L3: a close is certified at the commit it landed."""

    def test_no_landed_commit_is_refused_before_any_read(self):
        exc = self.assertRefused("sources_not_given", self.check,
                                 landed_commit=None)
        self.assertIn("landed commit is required", str(exc))
        self.assertRefused("sources_not_given", self.check, landed_commit="abc")

    def test_runs_of_another_tree_are_a_failed_source(self):
        exc = self.assertRefused(
            "sources_incomplete", self.check,
            read_runs=lambda: [view("G", "d" * 40, "success", ("suites",), NOW)])
        self.assertIn("another tree", str(exc))


class Times(Base):
    """L5: one moment format; anything else never heals."""

    def red_then_green(self, started, later):
        return lambda: [view("R", LANDED, "failure", ("suites",), started),
                        view("G", LANDED, "success", ("suites",), later)]

    def test_a_later_green_moment_heals(self):
        result = self.check(read_runs=self.red_then_green(
            "2026-12-24T08:00:00Z", "2026-12-24T09:00:00Z"))
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_an_offset_time_heals_nothing(self):
        result = self.check(read_runs=self.red_then_green(
            "2026-12-24T08:00:00Z", "2026-12-24T09:00:00+05:00"))
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])

    def test_a_time_without_z_heals_nothing(self):
        result = self.check(read_runs=self.red_then_green(
            "2026-12-24T08:00:00", "2026-12-24T09:00:00"))
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])
        self.assertIn("UTC with Z", result.residuals[0].detail)


class Origin(Base):
    """L6: each test's origin is its own repository."""

    def test_the_origin_is_this_test_s_own(self):
        url = git(self.repo, "remote", "get-url", "origin")
        self.assertIn(str(self.dir.name), url)
        self.assertNotIn("bvh-residual-git-", url)


class Settling(Base):
    """The caller's own writes are reported as settling, not as residuals."""

    def test_an_own_open_intent_is_settling_not_a_residual(self):
        self.intent("W-1", ticket_key=TICKET, state="WRITTEN")
        result = self.check(own_intents=("W-1",))
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)
        self.assertEqual([(one[0], one[1], one[2]) for one in result.settling],
                         [("W-1", "comment", "WRITTEN")])
        body = result.as_dict()
        self.assertEqual(body["settling"][0]["intent_id"], "W-1")

    def test_another_ticket_s_intent_is_refused(self):
        self.intent("W-9", ticket_key=OTHER, state="WRITTEN")
        exc = self.assertRefused("intent_not_open", self.check,
                                 own_intents=("W-9",))
        self.assertIn("never another ticket", str(exc))

    def test_an_id_that_is_not_open_is_refused(self):
        self.intent("W-1", ticket_key=TICKET, state="CONFIRMED")
        self.assertRefused("intent_not_open", self.check, own_intents=("W-1",))

    def test_a_settled_intent_is_not_settled_twice(self):
        self.intent("W-1", ticket_key=TICKET, state="WRITTEN")
        result = self.check(own_intents=("W-1",))
        self.assertEqual(len(result.settling), 1)


class Merged(Base):
    """The lead's honest-merge scenes (L1, L2): a sprint's every-day case."""

    def lane(self):
        work = self.repo
        (work / "work.txt").write_text("work\n", encoding="utf-8")
        git(work, "add", "work.txt")
        git(work, "commit", "-q", "-m", "work")
        git(work, "checkout", "-q", "-b", BRANCH)
        head = git(work, "rev-parse", "HEAD")
        git(work, "push", "-q", "-u", "origin", BRANCH)
        self.conn.execute("UPDATE tickets SET branch=? WHERE key=?",
                          (BRANCH, TICKET))
        return head

    def merge_on_the_platform(self, target, delete):
        url = git(self.repo, "remote", "get-url", "origin")
        platform = self.dir / "platform"
        subprocess.run(["git", "clone", "-q", url, str(platform)], check=True,
                       capture_output=True, timeout=120)
        own_user(platform, "platform@example.invalid")
        if target != "main":
            git(platform, "checkout", "-q", "-b", target, "origin/main")
        git(platform, "merge", "-q", "--no-ff", "-m", "merge",
            "origin/" + BRANCH)
        git(platform, "push", "-q", "origin", target)
        landed = git(platform, "rev-parse", "HEAD")
        if delete:
            git(platform, "push", "-q", "origin", "--delete", BRANCH)
        return landed

    def closed(self, landed):
        return self.check(repo=self.repo, read_branch=None,
                          landed_commit=landed,
                          read_runs=self.runs_of(landed))

    def test_merged_into_main_with_the_branch_kept(self):
        self.lane()
        result = self.closed(self.merge_on_the_platform("main", False))
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_merged_into_an_integration_branch_with_the_branch_deleted(self):
        self.lane()
        result = self.closed(self.merge_on_the_platform("integration/s2", True))
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_pushed_but_never_merged_is_refused(self):
        self.lane()
        base = git(self.repo, "rev-parse", "origin/main")
        result = self.closed(base)
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["unpushed_commit"])
        self.assertIn(base, result.residuals[0].detail)

    def test_merged_then_one_more_commit_pushed_is_refused(self):
        self.lane()
        landed = self.merge_on_the_platform("main", False)
        (self.repo / "more.txt").write_text("more\n", encoding="utf-8")
        git(self.repo, "add", "more.txt")
        git(self.repo, "commit", "-q", "-m", "more")
        git(self.repo, "push", "-q", "origin", BRANCH)
        result = self.closed(landed)
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["unpushed_commit"])
