#!/usr/bin/env python3
"""gov/item_receipts.py: one passed receipt per acceptance item of a landed ticket.

`closure_record._bind` binds one passed receipt per item, with `ticket_key` the
ticket, `acceptance_item` the item's own text and `tree_hash` the landed tree;
nothing wrote one, so no ticket could close (CLO-1). Everything here drives the
shipped tick on the recorded platform (`tests/platform_double.py`) and the durable
tracker: the rows are the governor's, and an item's proof is the ticket's own
"Proof" section.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_item_receipts.py" -v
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
import closure_record  # noqa: E402
import durable_tracker  # noqa: E402
import hosts  # noqa: E402
import item_receipts as module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import platform_double  # noqa: E402
import receipt_store  # noqa: E402
import tick as tick_module  # noqa: E402

NOW = "2026-12-26T00:00:00Z"
TICKET = "DEMO-11"
TICKET2 = "DEMO-12"
LANE = "7"
LANE2 = "8"
BASE = platform_double.BASE_BRANCH
REPO = platform_double.REPO
HEAD = platform_double.HEAD_SHA
TREE = "tree-head"
AT_A = "AT-A"
ITEM_ONE = "the gate refuses a bad head"
ITEM_TWO = "the ledger holds the event"
NODE_ONE = "core/tests/test_at_a.py::Case.test_one"

REGISTRY = {"was_ids": {},
            "entries": {AT_A: {"step": "S2", "status": "built",
                               "parts": [{"text": "one test in a suite",
                                          "test": NODE_ONE}]}}}

WORKFLOW = ("name: suites\non:\n  pull_request:\njobs:\n"
            "  suites:\n    runs-on: fixture\n    steps:\n"
            "      - run: |\n"
            "          $suites = @(\n"
            "            \"core/tests\"\n"
            "          )\n")

TEST_FILE = "class Case:\n    def test_one(self):\n        pass\n"

PROOF = ["1: " + NODE_ONE, "2: " + AT_A]


def body(proof=None, items=(ITEM_ONE, ITEM_TWO)):
    """The ticket's own words: its acceptance, and (optionally) its Proof."""
    lines = ["## Acceptance"] + ["- " + one for one in items]
    if proof is not None:
        lines += ["", "## Proof"] + list(proof)
    return "\n".join(lines) + "\n"


def platform(branch1="step/" + LANE, branch2=None):
    """A green landed head, and the tickets' merged branches on it."""
    one = platform_double.platform()
    one.blobs["blob-manifest"] = (
        b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}')
    one.blobs["blob-prepush"] = (
        b'{"schema": "bvh.prepush/1", "python": "3.10", '
        b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
        b'"jobs": []}')
    one.blobs["blob-workflow"] = WORKFLOW.encode("utf-8")
    one.blobs["blob-at-registry"] = json.dumps(REGISTRY).encode("utf-8")
    one.blobs["blob-test"] = TEST_FILE.encode("utf-8")
    one.trees[TREE].update(
        {"docs/ab/manifest.json": "blob-manifest",
         ".bvh/prepush.json": "blob-prepush",
         ".github/workflows/suites.yml": "blob-workflow",
         at_module.AT_REGISTRY: "blob-at-registry",
         "core/tests/test_at_a.py": "blob-test"})
    one.commits[HEAD]["tree"] = TREE
    one.runs.pop(platform_double.RUN_TWO, None)
    one.runs[platform_double.RUN_ONE].update(
        {"conclusion": "success",
         "jobs": [{"name": "suites", "conclusion": "success"}]})
    numbers = {}
    for branch in [branch1] + ([branch2] if branch2 else []):
        one.branches[branch] = HEAD
        number = one.add_pr(branch, BASE, "the lane's change", "")
        one.merge_now(number)
        numbers[branch] = number
    one.branches[BASE] = HEAD
    return one, numbers


class Base(GovCase):
    """One root, one platform, one landed ticket per test, and the shipped tick."""

    def setUp(self):
        super().setUp()
        self.ledger = ledger_module.Ledger(conn=self.conn)
        self.bodies = {}
        self.tracker_path = Path(self.roots.tmp) / "tracker.json"
        self.flush()

    def flush(self):
        """The tracker's world on disk, with every ticket body this test set."""
        self.tracker_path.unlink(missing_ok=True)
        durable_tracker.JsonTracker(
            self.tracker_path,
            seed_tickets={key: {"body": text, "state": "In Progress",
                                "title": "the ticket"}
                          for key, text in self.bodies.items()})

    def ticket(self, key=TICKET, text=None, branch="step/" + LANE, number=1,
               lane=LANE, tickets=None):
        self.ledger.create_ticket(self.conn, key, "the ticket", at=NOW)
        self.conn.execute("UPDATE tickets SET branch=?, pr_number=? WHERE key=?",
                          (branch, number, key))
        self.conn.commit()
        self.bodies[key] = text if text is not None else body(PROOF)
        self.flush()

    def governor(self, platform_state, pairs=((TICKET, LANE),)):
        documents = [dict(gov_kit.TARGET, key="t-" + lane, lane=lane, repo=REPO,
                          tracker_ticket=ticket, base_ref=BASE,
                          selection={"keys": [ticket]})
                     for ticket, lane in pairs]
        governor_body = self.roots.config(targets=documents, roster=[], cap=None,
                                          project=None,
                                          policy=gov_kit.TARGET["data_policy"])
        family = adapters.Adapters(
            "item-receipts-test",
            durable_tracker.JsonTracker(str(self.tracker_path)),
            hosts.GitHubHost(platform_double.github(platform_state), REPO,
                             principal=platform_double.APP), None)
        governor = tick_module.Governor(governor_body, adapters=family)
        self.addCleanup(governor.close)
        return governor

    def rows(self, sql, args=()):
        conn = sqlite3.connect(str(self.roots.db))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def items(self, ticket=TICKET):
        return self.rows("SELECT * FROM receipts WHERE ticket_key=? AND "
                         "acceptance_item NOT LIKE 'the required%' AND "
                         "acceptance_item NOT LIKE 'AT-%' ORDER BY rowid",
                         (ticket,))


class Proven(Base):
    def test_every_item_proven_is_one_receipt_per_item(self):
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(report.refused, {}, report.refused)
        issued = report.item_receipts["issued"]
        self.assertEqual(len(issued), 2, report.item_receipts)
        rows = self.items()
        self.assertEqual([row["acceptance_item"] for row in rows],
                         [closure_record.canonical_text(ITEM_ONE),
                          closure_record.canonical_text(ITEM_TWO)])
        for row in rows:
            self.assertEqual(row["ticket_key"], TICKET)
            self.assertEqual(row["tree_hash"], TREE)
            self.assertEqual(row["origin"], "code_host_run")
            self.assertEqual(row["provider_kind"], "code_host_run")
            self.assertEqual(row["provider_id"], platform_double.RUN_ONE)
            self.assertEqual(row["terminal_status"], "passed")
            self.assertEqual(row["verified_tree"], TREE)
            self.assertEqual(row["input_hash"], HEAD)
            store = receipt_store.ReceiptStore(self.ledger)
            self.assertEqual(store.validate(row["id"], TREE).receipt_id,
                             row["id"])
        # the artifact hash carries the item's own Proof nodes
        self.assertEqual(rows[0]["artifact_hash"],
                         module.proof_hash([NODE_ONE]))
        self.assertEqual(rows[1]["artifact_hash"], module.proof_hash([AT_A]))
        # the next tick writes nothing and covers both
        second = governor.run_tick()
        self.assertEqual(second.item_receipts["issued"], [],
                         second.item_receipts)
        self.assertEqual(len(second.item_receipts["covered"]), 2,
                         second.item_receipts)
        answer, why = module.items_for(governor, TICKET)
        self.assertIsNone(why)
        self.assertEqual([one["problem"] for one in answer["items"]],
                         [None, None])
        self.assertTrue(all(one["receipt"] for one in answer["items"]))
        # `closure_record._bind`'s own question, asked of the rows
        record = closure_record.ClosureRecord(
            self.ledger, governor.adapters.tracker, governor.register())
        items = [one["text"] for one in answer["items"]]
        bound = record._bind(TICKET, items, TREE, "RULE", None)
        self.assertEqual(sorted(bound), sorted(items))

    def test_a_rule_the_ticket_carries_is_tagged_and_not_duplicated(self):
        words = "the owner's rule, verbatim"
        items, why = module.items_of(
            body(["1: " + NODE_ONE, "RULE: " + AT_A],
                 items=(ITEM_ONE, words)), rule=words)
        self.assertIsNone(why)
        self.assertEqual([one["item"] for one in items], ["A1", "RULE"])
        self.assertEqual(items[1]["number"], 2)
        self.assertEqual(items[0]["text"], closure_record.canonical_text(
            ITEM_ONE))
        # a rule the text does not carry is prepended, as closure prepends it
        items, _ = module.items_of(body(["1: " + NODE_ONE], items=(ITEM_ONE,)),
                                   rule=words)
        self.assertEqual([one["item"] for one in items], ["RULE", "A1"])


class Unproven(Base):
    def test_one_item_without_a_proof_line_gets_no_receipt_and_is_named(self):
        one, numbers = platform()
        self.ticket(text=body(["1: " + NODE_ONE]),
                    number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(len(report.item_receipts["issued"]), 1,
                         report.item_receipts)
        codes = [one["code"] for one in report.item_receipts["named"]]
        self.assertIn("proof_missing", codes, report.item_receipts)
        self.assertEqual([row["acceptance_item"] for row in self.items()],
                         [closure_record.canonical_text(ITEM_ONE)])

    def test_a_test_that_does_not_exist_is_named_and_not_receipted(self):
        one, numbers = platform()
        self.ticket(text=body(["1: core/tests/test_at_a.py::Case.test_absent",
                               "2: " + AT_A]),
                    number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        codes = [one["code"] for one in report.item_receipts["named"]]
        self.assertIn("test_missing", codes, report.item_receipts)
        self.assertEqual([row["acceptance_item"] for row in self.items()],
                         [closure_record.canonical_text(ITEM_TWO)])

    def test_a_test_outside_the_suites_is_named_and_never_receipted(self):
        one, numbers = platform()
        self.ticket(text=body(["1: docs/oracle/test_gate.py::Case.test",
                               "2: " + AT_A]),
                    number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertIn("test_outside",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        self.assertEqual([row["acceptance_item"] for row in self.items()],
                         [closure_record.canonical_text(ITEM_TWO)])


class Edited(Base):
    def test_a_proof_edited_after_the_receipt_is_named_not_silently_rebound(self):
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        governor.run_tick()
        first = self.items()
        self.assertEqual(len(first), 2)
        hashes = [row["artifact_hash"] for row in first]
        # the author edits item 1's Proof to name two nodes
        self.bodies[TICKET] = body(["1: " + NODE_ONE + ", " + AT_A,
                                    "2: " + AT_A])
        self.flush()
        report = governor.run_tick()
        self.assertIn("proof_changed",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        # the store allows one passed row per item and tree: nothing new
        self.assertEqual(len(self.items()), 2, self.items())
        self.assertEqual([row["artifact_hash"] for row in self.items()],
                         hashes)
        answer, _why = module.items_for(governor, TICKET)
        self.assertEqual(answer["items"][0]["problem"], "proof_changed")


class Shared(Base):
    def test_two_tickets_with_the_same_item_text_get_their_own_receipts(self):
        one, numbers = platform(branch2="step/" + LANE2)
        self.ticket(number=numbers["step/" + LANE])
        self.ticket(key=TICKET2, branch="step/" + LANE2, lane=LANE2,
                    number=numbers["step/" + LANE2])
        governor = self.governor(one, pairs=((TICKET, LANE), (TICKET2, LANE2)))
        report = governor.run_tick()
        self.assertEqual(len(report.item_receipts["issued"]), 4,
                         report.item_receipts)
        for ticket in (TICKET, TICKET2):
            rows = self.items(ticket)
            self.assertEqual([row["acceptance_item"] for row in rows],
                             [closure_record.canonical_text(ITEM_ONE),
                              closure_record.canonical_text(ITEM_TWO)],
                             ticket)
            self.assertTrue(all(row["tree_hash"] == TREE for row in rows))
        # one row per ticket and item: the same text, two tickets
        self.assertEqual(len({row["id"] for row in self.items(TICKET)}
                             & {row["id"] for row in self.items(TICKET2)}), 0)


class Kill(Base):
    def test_a_kill_between_two_receipts_leaves_one_and_the_next_tick_writes_it(self):
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        at_module.stage(governor)                # the AT stage records the tree
        seen = []

        def boom(entry):
            seen.append(entry["item"])
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            module.stage(governor, after_item=boom)
        self.assertEqual(seen, ["A1"])
        self.assertEqual(len(self.items()), 1, self.items())
        # the next tick covers the first and writes the second
        report = governor.run_tick()
        self.assertEqual(len(report.item_receipts["covered"]), 1,
                         report.item_receipts)
        self.assertEqual(len(report.item_receipts["issued"]), 1,
                         report.item_receipts)
        self.assertEqual(len(self.items()), 2, self.items())


if __name__ == "__main__":
    unittest.main()
