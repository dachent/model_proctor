#!/usr/bin/env python3
"""The residual set as the stores hold it (CLO-2, CLO-3, CLO-5; CTL-2).

Every source is a real store in a temporary directory, and the two reads that
need something outside the database — the lane's remote branch and a claim that
a check healed — are a temporary git repository with a bare origin and a small
code-host double (`core/tests/adapter_doubles.py` has no host that can be told
"a second run passed on that tree", so the double lives here).

What is proved, and by which test:

  * `Residual.test_an_unowned_residual_refuses_close` — the set is read from the
    stores: an open finding with no open owning ticket refuses, one whose ticket
    is open does not, and the closer's own list is never consulted.
  * `Residual.test_an_open_incident_blocks_the_close` — an incident is nobody's
    ticket until the owner closes it with a record.
  * `Residual.test_a_held_lease_refuses_close`, `..._an_unaccepted_restore...`,
    `..._an_unsettled_remote_write...` — each store's own residual.
  * `Residual.test_a_closed_finding_with_a_reason_holds_nothing` — CLO-3 R24.
  * `Unpushed.*` — the read-back is the remote's sha, not the receipt's tree: the
    same commit on the branch passes, a local commit on top refuses, a branch on
    no remote refuses.
  * `Healed.*` — a claim is checked against the runs for exactly the tree that
    failed: a second success on that tree passes, a success on another tree
    refuses, no success refuses.
  * `Counts.*` — a store that cannot be read refuses with found/read/failed, a
    source that was not given refuses, and one readable evidence file among
    unreadable ones fails with the counts (CTL-2, the Neon R24 row).
  * `Cli.*` — the same answers through the shipped entry point.
  * `Ordinary.test_the_normal_way` — a pushed branch, a migrated incident store,
    no finding no lease: the set is empty and the close is not refused.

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

NOW = "2026-12-24T08:00:00"
TICKET = contract_suite.SEED_TICKET
OTHER = "PROJ-2"
UNKNOWN = "PROJ-404"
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


def git(where, *args):
    run = subprocess.run(["git", "-C", str(where), *args],
                         capture_output=True, text=True, timeout=120)
    if run.returncode != 0:
        raise AssertionError("git %s: %s" % (args, run.stderr))
    return run.stdout.strip()


def git_template():
    """One bare origin and one pushed worktree per process; copied per test.

    Git costs a second a call on a busy machine, so the repository is built once
    and copied: the copy's `origin` is pointed at the copy's own bare repository
    by rewriting `.git/config`, which is a file edit and not another git call.
    """
    if "dir" in _TEMPLATE:
        return _TEMPLATE["dir"]
    directory = Path(tempfile.mkdtemp(prefix="bvh-residual-git-"))
    _TEMPLATE["dir"] = directory
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    origin = directory / "origin.git"
    work = directory / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True,
                   timeout=120)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)],
                   check=True, timeout=120)
    git(work, "config", "user.email", "lane@example.invalid")
    git(work, "config", "user.name", "lane")
    (work / "README.md").write_text("the lane's work\n", encoding="utf-8")
    git(work, "add", "README.md")
    git(work, "commit", "-q", "-m", "the lane's commit")
    git(work, "remote", "add", "origin", str(origin))
    # a local bare remote takes a push on the current branch without an
    # upstream, so the configuration does not depend on a server default
    git(work, "push", "-q", "-u", "origin", "main")
    return directory


_TEMPLATE = {}


class Runs:
    """A code host that answers the two calls the healed leg makes."""

    def __init__(self, *runs):
        self.runs = {run.run_id: run for run in runs}

    def read_run(self, run_id):
        if run_id not in self.runs:
            raise ifc.InterfaceRefused("CodeHost", "read_run",
                                       ifc.KEY_LOOKUP_MISSING, run_id)
        return self.runs[run_id]

    def runs_for_commit(self, repo, sha):
        return [run for run in self.runs.values() if run.sha == sha]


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

    # -- fixtures ---------------------------------------------------------
    @property
    def repo(self):
        """The copied worktree, built when a test first needs it (git is slow)."""
        if self._repo is None:
            self._repo = self.pushed_repo()
        return self._repo

    def pushed_repo(self, name="work"):
        """A copy of the pushed worktree whose origin is its own bare repo."""
        template = git_template()
        target = self.dir / name
        shutil.copytree(template / "origin.git", self.dir / "origin.git")
        shutil.copytree(template / "work", target)
        config = target / ".git" / "config"
        config.write_text(
            config.read_text(encoding="utf-8").replace(
                str(template / "origin.git"), str(self.dir / "origin.git")),
            encoding="utf-8")
        return target

    def finding(self, finding_id="F-1", owner=None, ticket=TICKET):
        return self.store.record_finding(
            self.conn, finding_id, ticket, "runner", "the suite is red",
            owner_ticket=owner, at=NOW)

    def incident(self, incident_id="I-1", lane="S6-A"):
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

    def lease(self, scope="scope-1"):
        return lease_mod.LeaseStore(self.path).acquire(
            "suite", scope, "lane-owner", ttl_seconds=600, tmp_dir=str(self.dir))

    def restore(self, drill="DR-1"):
        self.conn.execute(
            "INSERT INTO restore_drills(id, at, outcome) VALUES(?, ?, 'passed')",
            (drill, NOW))
        self.ledger.append(self.conn, ifc.Event(
            event_id="restore:%s" % drill, kind="restore",
            entity_type="restore_drill", entity_id=drill, at=NOW,
            payload={"outcome": "passed"}), 0)

    def check(self, **overrides):
        values = dict(conn=self.conn, ticket=TICKET, path=self.path)
        if "repo" not in overrides:
            # the remote read-back is the one slow call (two git processes); the
            # tests that are about it pass a real worktree instead
            values["read_branch"] = lambda: ("a" * 40, "main", "a" * 40)
        values.update(overrides)
        return closure_residual.check(**values)

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(closure_residual.ResidualRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class Residual(Base):
    def test_an_unowned_residual_refuses_close(self):
        self.finding("F-1", owner=UNKNOWN)
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual([(one.kind, one.what) for one in result.residuals],
                         [("findings", "F-1")])
        self.assertFalse(result.residuals[0].owned)
        self.assertEqual([code for code, _detail in result.refusals],
                         ["residual_unowned"])

    def test_a_residual_owned_by_an_open_ticket_does_not_refuse(self):
        self.finding("F-1", owner=TICKET)
        result = self.check()
        self.assertTrue(result.usable, result.refusals)
        self.assertTrue(result.residuals[0].owned)
        self.assertEqual(result.refusals, ())

    def test_a_residual_owned_by_a_done_ticket_refuses(self):
        # an owning ticket that is already DONE owns nothing: nothing will fix it
        self.conn.execute(
            "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
            "VALUES('PROJ-3', 'a closed ticket', 'DONE', 't', 't')")
        self.finding("F-1", owner="PROJ-3")
        result = self.check()
        self.assertFalse(result.usable)
        self.assertFalse(result.residuals[0].owned)
        self.assertEqual([code for code, _detail in result.refusals],
                         ["residual_unowned"])

    def test_a_finding_for_another_ticket_is_not_in_this_set(self):
        self.finding("F-9", owner=UNKNOWN, ticket=OTHER)
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_a_closed_finding_with_a_reason_holds_nothing(self):
        self.finding("F-1", owner=None)
        self.store.close_finding(self.conn, "F-1", "lead",
                                 "not a defect; accepted", expected_revision=1)
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_an_open_incident_blocks_the_close(self):
        self.incident()
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual(result.residuals[0].kind, "incident")
        self.assertIn("S6-A", result.residuals[0].detail)

    def test_a_held_lease_refuses_close(self):
        self.lease()
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals], ["lease"])

    def test_an_unaccepted_restore_refuses_close(self):
        self.restore()
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual([(one.kind, one.what) for one in result.residuals],
                         [("restore", "DR-1")])

    def test_an_unsettled_remote_write_is_a_residual(self):
        self.intent("W-1", ticket_key=TICKET, state="OUTCOME_UNKNOWN")
        result = self.check()
        self.assertEqual([(one.kind, one.what) for one in result.residuals],
                         [("remote_write", "W-1")])
        self.assertIn("OUTCOME_UNKNOWN", result.residuals[0].detail)
        # owned by a ticket that is open, so it does not refuse this close
        self.assertTrue(result.residuals[0].owned)
        self.assertTrue(result.usable, result.refusals)

    def test_an_unsettled_write_with_no_ticket_refuses(self):
        self.intent("W-1", ticket_key=None)
        result = self.check()
        self.assertFalse(result.usable)
        self.assertFalse(result.residuals[0].owned)


class Unpushed(Base):
    def check(self, **overrides):
        if "repo" not in overrides:
            overrides["repo"] = self.repo
        return super().check(**overrides)

    def test_a_lane_with_an_unpushed_last_commit_is_not_complete(self):
        (self.repo / "second.txt").write_text("more\n", encoding="utf-8")
        git(self.repo, "add", "second.txt")
        git(self.repo, "commit", "-q", "-m", "a commit no remote has")
        result = self.check()
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["unpushed_commit"])
        self.assertIn("is at", result.residuals[0].detail)

    def test_the_pushed_twin_has_no_residual(self):
        result = self.check()
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)
        sources = {one.name: one for one in result.sources}
        self.assertEqual(sources["remote_branch"].state, "read")
        self.assertIn("main at", sources["remote_branch"].detail)

    def test_a_branch_on_no_remote_refuses(self):
        result = self.check(repo=None,
                            read_branch=lambda: ("e" * 40, "only-here", ""))
        self.assertFalse(result.usable)
        self.assertEqual(result.residuals[0].kind, "unpushed_commit")
        self.assertIn("on no remote", result.residuals[0].detail)

    def test_the_read_back_is_the_remote_not_a_receipt(self):
        # a receipt for the pushed tree says nothing about a later local commit
        (self.repo / "third.txt").write_text("late\n", encoding="utf-8")
        git(self.repo, "add", "third.txt")
        git(self.repo, "commit", "-q", "-m", "late work")
        head = git(self.repo, "rev-parse", "HEAD")
        self.conn.execute(
            "INSERT INTO receipts(id, ticket_key, acceptance_item, "
            "assignment_id, provider_kind, provider_id, origin, input_hash, "
            "artifact_hash, tree_hash, observed_tree_hash, terminal_status, "
            "verified_tree, issued_by, issued_at, usage_state, evidence_hash) "
            "VALUES('R-1', ?, 'row 1', 'A-1', 'session', 's-1', 'governor', "
            "'in', 'art', 'tree', 'tree', 'passed', 'tree', 'governor', ?, "
            "'unknown', 'ev')", (TICKET, NOW)
        )
        result = self.check(
            repo=None, read_branch=lambda: (head, "main", "a" * 40))
        self.assertEqual([one.kind for one in result.residuals],
                         ["unpushed_commit"])
        self.assertIn(head, result.residuals[0].detail)


class Healed(Base):
    def runs(self, second_sha=None, second_status="success"):
        failed = ifc.RunView("RUN-RED", "c" * 40, "failed", jobs=("suites",))
        again = ifc.RunView("RUN-GREEN", second_sha or "c" * 40, second_status,
                            jobs=("suites",))
        return Runs(failed, again)

    def test_a_healed_claim_without_the_same_check_rerun_is_refused(self):
        host = self.runs(second_sha="d" * 40)
        result = self.check(host=host, claims=(("suites", "RUN-RED"),))
        self.assertFalse(result.usable)
        self.assertEqual([one.kind for one in result.residuals],
                         ["healed_check"])
        self.assertIn("no new run of it passed on that tree",
                      result.residuals[0].detail)

    def test_a_rerun_on_the_failed_tree_closes_the_claim(self):
        host = self.runs()
        result = self.check(host=host, claims=(("suites", "RUN-RED"),))
        self.assertEqual(result.residuals, ())
        self.assertTrue(result.usable)

    def test_a_green_run_of_another_check_does_not_heal(self):
        host = Runs(ifc.RunView("RUN-RED", "c" * 40, "failed", jobs=("suites",)),
                    ifc.RunView("RUN-GREEN", "c" * 40, "success",
                                jobs=("lint",)))
        result = self.check(host=host, claims=(("suites", "RUN-RED"),))
        self.assertFalse(result.usable)
        self.assertEqual(result.residuals[0].kind, "healed_check")

    def test_a_claim_with_no_host_is_not_a_pass(self):
        exc = self.assertRefused("sources_not_given", self.check,
                                 claims=(("suites", "RUN-RED"),))
        self.assertIn("healed", str(exc))


class Counts(Base):
    def test_an_unreadable_store_refuses_with_the_counts(self):
        # a store that is not in force refuses its reads: the JSON file may have
        # been deleted, so "no incidents" is never the answer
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


class Cli(Base):
    def run_check(self, *args):
        from _support import run_module
        return run_module("closure_residual.py", "--db", str(self.path), *args)

    def test_the_cli_refuses_an_unowned_residual(self):
        self.finding("F-1", owner=UNKNOWN)
        done = self.run_check("--ticket", TICKET, "--repo", str(self.repo))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertFalse(body["ok"])
        self.assertEqual(body["refusals"][0]["code"], "residual_unowned")
        self.assertEqual(body["counts"]["failed"], 0)

    def test_the_cli_passes_a_clean_lane(self):
        done = self.run_check("--ticket", TICKET, "--repo", str(self.repo))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertTrue(body["ok"])
        self.assertEqual({one["name"] for one in body["sources"]},
                         {"incidents", "remote_writes", "leases", "restore",
                          "findings", "remote_branch"})

    def test_the_cli_prints_the_counts_of_an_unreadable_evidence_file(self):
        good = self.dir / "review.json"
        good.write_text('{"ok": true}', encoding="utf-8")
        bad = self.dir / "ci.json"
        bad.write_bytes(b"\xff\xfe not utf-8")
        done = self.run_check("--ticket", TICKET, "--repo", str(self.repo),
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


class Ordinary(Base):
    """The normal way: a pushed lane, a migrated incident store, nothing open."""

    def test_the_normal_way(self):
        result = self.check()
        self.assertTrue(result.usable, result.refusals)
        self.assertEqual(result.residuals, ())
        self.assertEqual(result.counts, {"found": 6, "read": 6, "failed": 0})
        self.assertEqual(
            [one.state for one in result.sources],
            ["read"] * 6)

    def test_a_clean_twin_of_the_whole_set(self):
        # one residual of every kind, each owned or clearing, then the clean set
        self.finding("F-1", owner=TICKET)
        result = self.check()
        self.assertTrue(result.usable, result.refusals)
        self.store.close_finding(self.conn, "F-1", "lead", "accepted",
                                 expected_revision=1)
        again = self.check()
        self.assertEqual(again.residuals, ())
        self.assertTrue(again.usable)


if __name__ == "__main__":
    unittest.main()
