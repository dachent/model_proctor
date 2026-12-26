#!/usr/bin/env python3
"""gov/at_receipts.py: the receipt an acceptance item's `at_green` stands on.

The producer observes the **landed tree** (the target's base branch head) through
RECEIPT's own verdict functions and `receipts.tree_of`, records that tree per
repo and base, and writes one receipt per AT and tree whose every part's test a
required job really runs. Everything here drives the shipped tick on the recorded
platform (`tests/platform_double.py`) behind the bar's real adapters: the rows are
the ones the governor wrote, the record is its own, and `hold_eval` reads them.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_at_receipts.py" -v
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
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
TICKET2 = "DEMO-12"
LANE = "7"
LANE2 = "8"
BASE = platform_double.BASE_BRANCH
BASE2 = "release/1"
REPO = platform_double.REPO
BASE_SHA = platform_double.BASE_SHA
BASE_TREE = "tree-base"
AT_A = "AT-A"
AT_NO_TEST = "AT-B"
AT_OUTSIDE = "AT-C"
AT_PENDING = "AT-P"
AT_PARTIAL = "AT-D"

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
        AT_PARTIAL: {"step": "S2", "status": "built",
                     "parts": [{"text": "one proven part", "test":
                                "core/tests/test_d.py::Case.test"},
                               {"text": "one part still owed",
                                "remaining": "S11f"}]},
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


def green_landed(tree=BASE_TREE, run="run-base", sha=BASE_SHA):
    """The fixture with one green run of the base branch's head."""
    state = blobs(platform_double.platform())
    state.commits.setdefault(sha, {"tree": tree, "message": "the landed head",
                                   "parents": []})
    state.commits[sha]["tree"] = tree
    state.runs[run] = {"sha": sha, "status": "completed",
                       "conclusion": "success",
                       "started_at": "2026-12-24T10:00:00Z",
                       "jobs": [{"name": "suites", "conclusion": "success"}]}
    return state


def red_landed(tree="tree-red", run="run-red", sha=BASE_SHA):
    """The same, with the head's run red."""
    state = green_landed(tree=tree, run=run, sha=sha)
    state.trees[tree] = dict(state.trees[BASE_TREE])
    state.runs[run]["conclusion"] = "failure"
    state.runs[run]["started_at"] = "2026-12-24T12:00:00Z"
    state.runs[run]["jobs"] = [{"name": "suites", "conclusion": "failure"}]
    return state


class Counting:
    """A host that counts the reads a tick spends through it."""

    def __init__(self, inner):
        self._inner = inner
        self.reads = []

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if not callable(value):
            return value

        def counted(*args, **kwargs):
            self.reads.append(name)
            return value(*args, **kwargs)
        return counted

    def count(self, name):
        return self.reads.count(name)


class Base(GovCase):
    """One root, one platform, and the shipped tick over both."""

    def setUp(self):
        super().setUp()
        self.ledger = ledger_module.Ledger(conn=self.conn)
        for ticket in (TICKET, TICKET2):
            self.ledger.create_ticket(self.conn, ticket, "a target's ticket",
                                      at=NOW)
        self.conn.commit()

    def target(self, lane=LANE, ticket=TICKET, base=BASE):
        return dict(gov_kit.TARGET, key="t-" + lane, lane=lane, repo=REPO,
                    tracker_ticket=ticket, base_ref=base,
                    selection={"keys": [ticket]})

    def governor(self, state, targets=None, checkout=None, dialect="github"):
        documents = targets or [self.target()]
        body = self.roots.config(targets=documents, roster=[], cap=None,
                                 project=None,
                                 policy=gov_kit.TARGET["data_policy"])
        if checkout is not None:
            body["repo_checkout"] = str(checkout)
        raw = (hosts.GitHubHost(platform_double.github(state), REPO,
                                principal=platform_double.APP)
               if dialect == "github"
               else hosts.BitbucketHost(platform_double.bitbucket(state), REPO,
                                        principal="gov-bot"))
        self.host = Counting(raw)
        family = adapters.Adapters(
            "at-receipts-test",
            durable_tracker.JsonTracker(str(self.roots.tmp / "tracker.json")),
            self.host, None)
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
            return self.rows("SELECT * FROM receipts ORDER BY rowid")
        return self.rows("SELECT * FROM receipts WHERE acceptance_item=? "
                         "ORDER BY rowid", (at_id,))

    def tree_now(self, base=BASE):
        record = at_module.landed(self.conn, REPO, base)
        return (record or {}).get("tree")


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
        # the landed tree is recorded, one event, and it is this tree
        self.assertEqual(self.tree_now(), BASE_TREE)
        self.assertEqual(len(self.rows(
            "SELECT 1 FROM events WHERE entity_type='base'")), 1)
        # the landed record is written before the holds in this tick (the join's
        # one order), so the hold reads it here and releases in the same tick
        self.assertIn(hold.hold_id,
                      [one["hold_id"] for one in first.hold["released"]],
                      first.hold)
        self.assertEqual(hold_eval.active(governor.register()), [])
        # the same tree again writes none
        self.assertEqual(governor.run_tick().at_receipts["issued"], [])
        self.assertEqual(len(self.receipts(AT_A)), 1)

    def test_an_unchanged_head_costs_only_the_head_and_the_runs(self):
        governor = self.governor(green_landed())
        governor.run_tick()
        self.host.reads = []
        # the stage itself: the item stage beside it reads its own blobs, so the
        # cost this test is about is the AT stage's
        second = at_module.stage(governor)
        self.assertEqual(second["unchanged"], ["t-" + LANE], second)
        self.assertEqual(second["issued"], [])
        # the head and the runs: nothing else the stage reads is asked for
        self.assertEqual(self.host.count("tree_of"), 0)
        self.assertEqual(self.host.count("read_blob"), 0,
                         [one for one in self.host.reads
                          if "read_blob" in str(one)])


class UnreadableNow(Base):
    """T7-C: a failed read keeps the last complete landed record and the hold."""

    def down(self):
        inner = self.host

        def refuse(ref):
            raise ifc.InterfaceRefused("CodeHost", "read_head",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the host is down")
        inner.read_head = refuse

    def up(self):
        # the Counting proxy forwards to the real adapter again
        self.host.__dict__.pop("read_head", None)

    def events(self):
        return self.rows("SELECT seq FROM events WHERE entity_type='base' "
                         "ORDER BY seq")

    def test_a_second_failure_carries_the_tree_and_writes_no_second_event(self):
        # the carry lasts across failures, not for one read: three failed ticks
        # in a row keep the same tree and the same last complete time, and only
        # the first failure writes a record (the clock alone is not a change)
        governor = self.governor(green_landed())
        governor.run_tick()
        before = at_module.landed(self.conn, REPO, BASE)
        self.assertTrue(before["complete"], before)
        self.assertEqual(len(self.events()), 1)
        hold = self.hold(governor)
        self.down()
        for attempt in range(3):
            report = governor.run_tick()
            self.assertEqual(report.refused, {}, report.refused)
            record = at_module.landed(self.conn, REPO, BASE)
            self.assertEqual(record["tree"], BASE_TREE, (attempt, record))
            self.assertFalse(record["complete"], (attempt, record))
            self.assertEqual(record["last_read"], before["at"], (attempt, record))
        self.assertEqual(len(self.events()), 2, self.events())
        reasons = [one.get("why") for one in report.hold["unreadable"]]
        self.assertTrue(all("last read %s" % before["at"] in str(one)
                            for one in reasons if one), reasons)
        # a good read records the tree again and releases the hold
        self.up()
        third = governor.run_tick()
        self.assertEqual(third.refused, {}, third.refused)
        self.assertTrue(at_module.landed(self.conn, REPO, BASE)["complete"])
        self.assertIn(hold.hold_id,
                      [one["hold_id"] for one in third.hold["released"]],
                      third.hold)

    def test_a_failed_read_keeps_the_tree_and_the_hold_says_when_it_last_read(self):
        governor = self.governor(green_landed())
        first = governor.run_tick()
        self.assertEqual(first.refused, {}, first.refused)
        before = at_module.landed(self.conn, REPO, BASE)
        self.assertTrue(before["complete"], before)
        self.assertEqual(before["tree"], BASE_TREE)
        hold = self.hold(governor)
        self.down()
        second = governor.run_tick()
        self.assertEqual(second.refused, {}, second.refused)
        entry = second.at_receipts["trees"][0]
        self.assertEqual(entry["state"], "not_observed", second.at_receipts)
        self.assertEqual(entry["code"], "head_unreadable", second.at_receipts)
        after = at_module.landed(self.conn, REPO, BASE)
        # the last complete tree is kept, the record is not complete, and the
        # time it was read travels with it
        self.assertEqual(after["tree"], BASE_TREE, after)
        self.assertFalse(after["complete"], after)
        self.assertEqual(after["last_read"], before["at"], (before, after))
        self.assertEqual(after["error"], "head_unreadable", after)
        # the hold is not released, and its reason says when the tree was read
        self.assertEqual(second.hold["released"], [], second.hold)
        reasons = [one.get("why") for one in second.hold["unreadable"]]
        self.assertTrue(any("landed tree not readable now, last read"
                            in str(one) for one in reasons), reasons)
        self.assertTrue(any(str(before["at"]) in str(one) for one in reasons),
                        reasons)
        # a host that answers again re-records the tree and releases the hold
        self.up()
        third = governor.run_tick()
        self.assertEqual(third.refused, {}, third.refused)
        self.assertTrue(at_module.landed(self.conn, REPO, BASE)["complete"])
        self.assertIn(hold.hold_id,
                      [one["hold_id"] for one in third.hold["released"]],
                      third.hold)


class Unlinked(Base):
    def test_an_at_whose_parts_are_not_all_proven_gets_nothing_and_is_named(self):
        governor = self.governor(green_landed())
        hold = self.hold(governor, at_id=AT_PARTIAL)
        report = governor.run_tick()
        skipped = report.at_receipts["skipped"]
        self.assertEqual(skipped.get("partial", {}).get(AT_PARTIAL), [1], skipped)
        self.assertIn(AT_NO_TEST, skipped.get("partial", {}), skipped)
        self.assertIn(AT_OUTSIDE, skipped.get("outside_suites", []), skipped)
        self.assertIn(AT_PENDING, skipped.get("not_built", []), skipped)
        self.assertEqual(self.receipts(AT_PARTIAL), [])
        self.assertEqual(self.receipts(AT_NO_TEST), [])
        self.assertEqual(self.receipts(AT_OUTSIDE), [])
        governor.run_tick()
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
        self.assertEqual(self.tree_now(), "tree-red")
        self.assertFalse(hold_eval.at_green(self.conn, AT_A, "tree-red"))
        governor.run_tick()
        self.assertEqual([one.hold_id for one in hold_eval.active(
            governor.register())], [hold.hold_id])


class Again(Base):
    def test_a_red_head_after_a_green_one_makes_at_green_false(self):
        state = green_landed()
        governor = self.governor(state)
        governor.run_tick()
        self.assertTrue(hold_eval.at_green(self.conn, AT_A, BASE_TREE))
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
        self.assertFalse(hold_eval.at_green(self.conn, AT_A, "tree-red"))
        self.assertTrue(hold_eval.at_green(self.conn, AT_A, BASE_TREE))
        fresh = self.hold(governor)
        governor.run_tick()
        self.assertEqual([one.hold_id for one in hold_eval.active(
            governor.register())], [fresh.hold_id])


class Revert(Base):
    def test_a_revert_to_the_green_tree_is_green_again(self):
        state = green_landed()
        governor = self.governor(state)
        governor.run_tick()
        # the head lands red
        state.trees["tree-red"] = dict(state.trees[BASE_TREE])
        state.commits[BASE_SHA]["tree"] = "tree-red"
        state.runs.pop("run-base")
        state.runs["run-red"] = {"sha": BASE_SHA, "status": "completed",
                                 "conclusion": "failure",
                                 "started_at": "2026-12-24T12:00:00Z",
                                 "jobs": [{"name": "suites",
                                           "conclusion": "failure"}]}
        governor.run_tick()
        self.assertEqual(self.tree_now(), "tree-red")
        # the red head is reverted: the same tree as the first green one
        state.commits[BASE_SHA]["tree"] = BASE_TREE
        state.runs.pop("run-red")
        state.runs["run-base"] = {"sha": BASE_SHA, "status": "completed",
                                  "conclusion": "success",
                                  "started_at": "2026-12-24T13:00:00Z",
                                  "jobs": [{"name": "suites",
                                            "conclusion": "success"}]}
        report = governor.run_tick()
        self.assertEqual(self.tree_now(), BASE_TREE, report.at_receipts)
        # nothing new is written (the passed row is there), and the fact is true
        self.assertEqual(report.at_receipts["issued"], [], report.at_receipts)
        self.assertEqual([one["tree_hash"] for one in self.receipts(AT_A)],
                         [BASE_TREE, "tree-red"])
        self.assertTrue(hold_eval.at_green(self.conn, AT_A, BASE_TREE))
        fresh = self.hold(governor)
        governor.run_tick()
        self.assertEqual(hold_eval.active(governor.register()), [])


class TwoBases(Base):
    def test_each_hold_follows_the_base_of_its_own_target(self):
        state = green_landed()
        state.branches[BASE2] = "c" * 40
        state.commits["c" * 40] = {"tree": "tree-two", "message": "the other base",
                                   "parents": []}
        state.trees["tree-two"] = dict(state.trees[BASE_TREE])
        state.runs["run-two"] = {"sha": "c" * 40, "status": "completed",
                                 "conclusion": "failure",
                                 "started_at": "2026-12-24T12:00:00Z",
                                 "jobs": [{"name": "suites",
                                           "conclusion": "failure"}]}
        targets = [self.target(), self.target(lane=LANE2, ticket=TICKET2,
                                              base=BASE2)]
        governor = self.governor(state, targets=targets)
        green_hold = self.hold(governor, scope=TICKET)
        red_hold = self.hold(governor, scope=TICKET2)
        first = governor.run_tick()
        self.assertEqual(len(first.at_receipts["issued"]), 2, first.at_receipts)
        self.assertEqual([(one["tree_hash"], one["terminal_status"])
                          for one in self.receipts(AT_A)],
                         [(BASE_TREE, "passed"), ("tree-two", "failed")])
        second = governor.run_tick()
        # the record and the holds run in one tick (the join's order): the green
        # hold went in the first, and the red one stays
        self.assertIn(green_hold.hold_id,
                      [one["hold_id"] for one in first.hold["released"]],
                      first.hold)
        self.assertEqual(second.hold["released"], [], second.hold)
        self.assertEqual([one.hold_id for one in hold_eval.active(
            governor.register())], [red_hold.hold_id])
        self.assertTrue(hold_eval.at_green(self.conn, AT_A, BASE_TREE))
        self.assertFalse(hold_eval.at_green(self.conn, AT_A, "tree-two"))


class TreeFromGit(Base):
    def test_a_host_that_states_no_tree_is_proved_from_the_checkout(self):
        checkout = Path(tempfile.mkdtemp(prefix="at-checkout-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(checkout,
                                                           ignore_errors=True))
        run = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(run + ["init", "-q", str(checkout)], check=True,
                       capture_output=True, timeout=120)
        (checkout / "one.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "one.txt"], cwd=str(checkout), check=True,
                       capture_output=True, timeout=120)
        subprocess.run(run + ["commit", "-qm", "the landed commit"],
                       cwd=str(checkout), check=True, capture_output=True,
                       timeout=120)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(checkout),
                             check=True, capture_output=True, text=True,
                             timeout=120).stdout.strip()
        tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"],
                              cwd=str(checkout), check=True, capture_output=True,
                              text=True, timeout=120).stdout.strip()
        state = green_landed(sha=sha)
        state.branches[BASE] = sha
        governor = self.governor(state, checkout=checkout, dialect="bitbucket")
        report = governor.run_tick()
        self.assertEqual(report.refused, {}, report.refused)
        self.assertEqual(len(report.at_receipts["issued"]), 1, report.at_receipts)
        self.assertEqual(self.tree_now(), tree)
        self.assertEqual(self.receipts(AT_A)[0]["tree_hash"], tree)
        self.assertTrue(hold_eval.at_green(self.conn, AT_A, tree))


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
            self.assertEqual(fourth.at_receipts["unchanged"], ["t-" + LANE],
                             fourth.at_receipts)
            self.assertEqual(len(self.receipts()), 5)
        finally:
            at_module.MAX_PER_TICK = original


if __name__ == "__main__":
    unittest.main()
