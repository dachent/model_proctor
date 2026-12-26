#!/usr/bin/env python3
"""gov/at_receipts.py: the receipt an acceptance item's `at_green` stands on.

The producer observes the **landed tree** (the target's base branch head) through
RECEIPT's own verdict functions, and writes one receipt per AT and tree whose
test a required job really runs. Everything here drives the shipped tick on the
recorded platform (`tests/platform_double.py`) behind the bar's real adapters:
the rows are the ones the governor wrote, and `hold_eval.at_green` reads them.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_at_receipts.py" -v
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
if str(_HERE.parent / "bar") not in sys.path:
    sys.path.insert(0, str(_HERE.parent / "bar"))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapters  # noqa: E402
import at_receipts as at_module  # noqa: E402
import durable_tracker  # noqa: E402
import hold_eval  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import platform_double  # noqa: E402
import targets as targets_module  # noqa: E402
import tick as tick_module  # noqa: E402

NOW = "2026-12-26T00:00:00Z"
TICKET = "DEMO-11"
LANE = "7"
BASE = platform_double.BASE_BRANCH
REPO = platform_double.REPO
BASE_SHA = platform_double.BASE_SHA
BASE_TREE = "tree-base"
AT_A = "AT-A"
AT_NO_TEST = "AT-B"
AT_OUTSIDE = "AT-C"
AT_PENDING = "AT-P"

REGISTRY = {
    "was_ids": {},
    "entries": {
        AT_A: {"step": "S2", "status": "built",
               "parts": [{"text": "one test in a suite", "test":
                          "core/tests/test_at_a.py::Case.test_one"}]},
        AT_NO_TEST: {"step": "S2", "status": "built",
                     "parts": [{"text": "still owed", "remaining": "S9"}]},
        AT_OUTSIDE: {"step": "S2", "status": "built",
                     "parts": [{"text": "a test outside every suite",
                                "test": "docs/oracle/test_c.py::Case.test"}]},
        AT_PENDING: {"step": "S2", "status": "pending"},
    },
}

WORKFLOW = ("name: suites\non:\n  pull_request:\njobs:\n"
            "  suites:\n    runs-on: fixture\n    steps:\n"
            "      - run: |\n"
            "          $suites = @(\n"
            "            \"core/tests\",\n"
            "            \"packages/arguspilot/tests\"\n"
            "          )\n")


def blobs(state):
    """The landed tree's own files: the inventory, the workflow, the AT registry."""
    state.blobs["blob-manifest"] = (
        b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}')
    state.blobs["blob-prepush"] = (
        b'{"schema": "bvh.prepush/1", "python": "3.10", '
        b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
        b'"jobs": []}')
    state.blobs["blob-workflow"] = WORKFLOW.encode("utf-8")
    state.blobs["blob-at-registry"] = json.dumps(REGISTRY).encode("utf-8")
    state.trees[BASE_TREE].update(
        {"docs/ab/manifest.json": "blob-manifest",
         ".bvh/prepush.json": "blob-prepush",
         ".github/workflows/suites.yml": "blob-workflow",
         at_module.AT_REGISTRY: "blob-at-registry"})
    return state


def green_landed(tree=BASE_TREE, run="run-base"):
    """The fixture with one green run of the base branch's head."""
    state = blobs(platform_double.platform())
    state.commits[BASE_SHA]["tree"] = tree
    state.runs[run] = {"sha": BASE_SHA, "status": "completed",
                       "conclusion": "success",
                       "started_at": "2026-12-24T10:00:00Z",
                       "jobs": [{"name": "suites", "conclusion": "success"}]}
    return state


def red_landed(tree="tree-red", run="run-red"):
    """The same, with the head's run red."""
    state = green_landed(tree=tree, run=run)
    state.trees[tree] = dict(state.trees[BASE_TREE])
    state.runs[run]["conclusion"] = "failure"
    state.runs[run]["started_at"] = "2026-12-24T12:00:00Z"
    state.runs[run]["jobs"] = [{"name": "suites", "conclusion": "failure"}]
    return state


class Base(GovCase):
    """One root, one platform, one target, and the shipped tick over both."""

    def setUp(self):
        super().setUp()
        self.ledger = ledger_module.Ledger(conn=self.conn)
        self.ledger.create_ticket(self.conn, TICKET, "the target's ticket",
                                  at=NOW)
        self.conn.commit()
        self.target = targets_module.read(
            dict(gov_kit.TARGET, key="t-" + LANE, lane=LANE, repo=REPO,
                 tracker_ticket=TICKET, base_ref=BASE,
                 selection={"keys": [TICKET]}))

    def governor(self, state):
        body = self.roots.config(targets=[dict(gov_kit.TARGET,
                                               key="t-" + LANE, lane=LANE,
                                               repo=REPO,
                                               tracker_ticket=TICKET,
                                               base_ref=BASE,
                                               selection={"keys": [TICKET]})],
                                 roster=[], cap=None, project=None,
                                 policy=gov_kit.TARGET["data_policy"])
        family = adapters.Adapters(
            "at-receipts-test",
            durable_tracker.JsonTracker(str(self.roots.tmp / "tracker.json")),
            hosts.GitHubHost(platform_double.github(state), REPO,
                             principal=platform_double.APP), None)
        governor = tick_module.Governor(body, adapters=family)
        self.addCleanup(governor.close)
        return governor

    def hold(self, governor, at_id=AT_A, scope=TICKET):
        return governor.register().place_hold(
            scope, "the acceptance item must be green", "github:comment:1",
            (ifc.HoldPredicate("at_green", at_id=at_id),))

    def rows(self, sql, args=()):
        conn = sqlite3.connect(str(self.roots.db))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def receipts(self, at_id=None):
        if at_id is None:
            return self.rows("SELECT * FROM receipts WHERE acceptance_item "
                             "NOT LIKE 'the %' ORDER BY rowid")
        return self.rows("SELECT * FROM receipts WHERE acceptance_item=? "
                         "ORDER BY rowid", (at_id,))


class Green(Base):
    def test_a_green_landed_head_is_one_receipt_and_the_hold_releases(self):
        governor = self.governor(green_landed())
        hold = self.hold(governor)
        first = governor.run_tick()
        self.assertEqual(first.refused, {}, first.refused)
        issued = first.at_receipts["issued"]
        self.assertEqual(len(issued), 1, first.at_receipts)
        row = self.receipts(AT_A)[0]
        self.assertEqual(row["id"], issued[0])
        self.assertEqual(row["acceptance_item"], AT_A)
        self.assertEqual(row["ticket_key"], TICKET)
        self.assertEqual(row["origin"], "code_host_run")
        self.assertEqual(row["provider_kind"], "code_host_run")
        self.assertEqual(row["provider_id"], "run-base")
        self.assertEqual(row["terminal_status"], "passed")
        self.assertEqual(row["tree_hash"], BASE_TREE)
        self.assertEqual(row["observed_tree_hash"], BASE_TREE)
        self.assertEqual(row["verified_tree"], BASE_TREE)
        self.assertEqual(row["input_hash"], BASE_SHA)
        self.assertEqual(row["issued_by"], "governor")
        self.assertEqual(row["assignment_id"], "landed:" + BASE_SHA[:12])
        # the hold reads the row on the next tick, and releases there
        second = governor.run_tick()
        self.assertIn(hold.hold_id,
                      [one["hold_id"] for one in second.hold["released"]],
                      second.hold)
        self.assertEqual(hold_eval.active(governor.register()), [])
        # the same tree again writes none
        third = governor.run_tick()
        self.assertEqual(third.at_receipts["issued"], [], third.at_receipts)
        self.assertEqual(len(self.receipts(AT_A)), 1)


class Unlinked(Base):
    def test_an_at_with_no_test_or_one_outside_the_suites_is_named_and_held(self):
        governor = self.governor(green_landed())
        hold = self.hold(governor, at_id=AT_NO_TEST)
        report = governor.run_tick()
        skipped = report.at_receipts["skipped"]
        self.assertIn(AT_NO_TEST, skipped.get("no_test", []), skipped)
        self.assertIn(AT_OUTSIDE, skipped.get("outside_suites", []), skipped)
        self.assertIn(AT_PENDING, skipped.get("not_built", []), skipped)
        self.assertEqual(self.receipts(AT_NO_TEST), [])
        self.assertEqual(self.receipts(AT_OUTSIDE), [])
        self.assertEqual(governor.run_tick().hold["released"], [])
        self.assertEqual([one.hold_id for one in hold_eval.active(
            governor.register())], [hold.hold_id])


class Red(Base):
    def test_a_red_landed_head_writes_a_failed_row_and_the_hold_stays(self):
        governor = self.governor(red_landed())
        hold = self.hold(governor)
        governor.run_tick()
        rows = self.receipts(AT_A)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["terminal_status"], "failed")
        self.assertEqual(rows[0]["tree_hash"], "tree-red")
        self.assertFalse(hold_eval.at_green(self.conn, AT_A))
        governor.run_tick()
        self.assertEqual([one.hold_id for one in hold_eval.active(
            governor.register())], [hold.hold_id])


class Again(Base):
    def test_a_red_head_after_a_green_one_makes_at_green_false(self):
        state = green_landed()
        governor = self.governor(state)
        governor.run_tick()
        self.assertTrue(hold_eval.at_green(self.conn, AT_A))
        # the head moves and the new run is red: a new tree, a failed row
        state.trees["tree-red"] = dict(state.trees[BASE_TREE])
        state.commits[BASE_SHA]["tree"] = "tree-red"
        state.runs.pop("run-base")
        state.runs["run-red"] = {"sha": BASE_SHA, "status": "completed",
                                 "conclusion": "failure",
                                 "started_at": "2026-12-24T12:00:00Z",
                                 "jobs": [{"name": "suites",
                                           "conclusion": "failure"}]}
        governor.run_tick()
        rows = self.receipts(AT_A)
        self.assertEqual([one["terminal_status"] for one in rows],
                         ["passed", "failed"], rows)
        self.assertEqual([one["tree_hash"] for one in rows],
                         [BASE_TREE, "tree-red"], rows)
        self.assertFalse(hold_eval.at_green(self.conn, AT_A))
        # a hold placed now is held, and no row was deleted
        fresh = self.hold(governor)
        governor.run_tick()
        self.assertEqual([one.hold_id for one in hold_eval.active(
            governor.register())], [fresh.hold_id])


class Bounded(Base):
    def test_at_most_n_are_written_and_the_rest_follow(self):
        state = green_landed()
        registry = json.loads(json.dumps(REGISTRY))
        for number in range(4):
            registry["entries"]["AT-X%d" % number] = {
                "status": "built",
                "parts": [{"text": "t", "test":
                           "core/tests/test_x%d.py::C.test" % number}]}
        state.blobs["blob-at-registry"] = json.dumps(registry).encode("utf-8")
        governor = self.governor(state)
        original = at_module.MAX_PER_TICK
        at_module.MAX_PER_TICK = 2
        try:
            first = governor.run_tick()
            self.assertEqual(len(first.at_receipts["issued"]), 2,
                             first.at_receipts)
            self.assertEqual(len(first.at_receipts["deferred"]), 3,
                             first.at_receipts)
            second = governor.run_tick()
            self.assertEqual(len(second.at_receipts["issued"]), 2,
                             second.at_receipts)
            self.assertEqual(len(second.at_receipts["deferred"]), 1,
                             second.at_receipts)
            third = governor.run_tick()
            self.assertEqual(len(third.at_receipts["issued"]), 1,
                             third.at_receipts)
            self.assertEqual(third.at_receipts["deferred"], [])
            fourth = governor.run_tick()
            self.assertEqual(fourth.at_receipts["issued"], [])
            self.assertEqual(len(self.receipts()), 5)
        finally:
            at_module.MAX_PER_TICK = original


if __name__ == "__main__":
    unittest.main()
