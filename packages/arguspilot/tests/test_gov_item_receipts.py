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
import shutil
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

import adapters  # noqa: E402
import at_receipts as at_module  # noqa: E402
import closure_record  # noqa: E402
import closure_store  # noqa: E402
import durable_tracker  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import item_receipts as module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import platform_double  # noqa: E402
import receipt_store  # noqa: E402
import tick as tick_module  # noqa: E402

NOW = "2026-12-26T00:00:00Z"
#: One A/B verdict a closure record can bind (the real writer records it).
VERDICT = {"id": "V-1", "verdict": "PASS", "paths": ["pkg/a.py"],
           "a_tree": "a" * 40, "b_tree": "b" * 40}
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

TEST_FILE = (
    "class Case:\n"
    "    def test_one(self):\n        pass\n\n"
    "    @unittest.skip(\"not yet\")\n"
    "    def test_skipped(self):\n        pass\n\n"
    "    @unittest.expectedFailure\n"
    "    def test_xfail(self):\n        pass\n\n\n"
    "@unittest.skip(\"whole class\")\n"
    "class Skipped:\n"
    "    def test_inside(self):\n        pass\n")

PROOF = ["1: " + NODE_ONE, "2: " + AT_A]


def body(proof=None, items=(ITEM_ONE, ITEM_TWO)):
    """The ticket's own words: its acceptance, and (optionally) its Proof."""
    lines = ["## Acceptance"] + ["- " + one for one in items]
    if proof is not None:
        lines += ["", "## Proof"] + list(proof)
    return "\n".join(lines) + "\n"


def platform(merged=("step/" + LANE,), opened=(), head=HEAD):
    """A green landed head, and the tickets' pull requests on it."""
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
    one.commits.setdefault(head, {"tree": TREE, "message": "the landed head",
                                  "parents": []})
    one.commits[head]["tree"] = TREE
    one.runs.pop(platform_double.RUN_TWO, None)
    one.runs[platform_double.RUN_ONE].update(
        {"sha": head, "conclusion": "success",
         "jobs": [{"name": "suites", "conclusion": "success"}]})
    numbers = {}
    for branch in opened:
        one.branches.setdefault(branch, head)
        numbers[branch] = one.add_pr(branch, BASE, "a change", "")
    for branch in merged:
        one.branches.setdefault(branch, head)
        number = one.add_pr(branch, BASE, "the lane's change", "")
        one.merge_now(number)
        numbers[branch] = number
    one.branches[BASE] = head if merged else platform_double.BASE_SHA
    return one, numbers


class Base(gov_kit.GovCase):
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
               lane=LANE, tickets=None, start=NOW):
        self.ledger.create_ticket(self.conn, key, "the ticket", at=start)
        self.conn.execute("UPDATE tickets SET branch=?, pr_number=? WHERE key=?",
                          (branch, number, key))
        self.conn.commit()
        self.bodies[key] = text if text is not None else body(PROOF)
        self.flush()

    def governor(self, platform_state, pairs=((TICKET, LANE),),
                 dialect="github", checkout=None, **over):
        documents = [dict(gov_kit.TARGET, key="t-" + lane, lane=lane, repo=REPO,
                          tracker_ticket=ticket, base_ref=BASE,
                          selection={"keys": [ticket]})
                     for ticket, lane in pairs]
        governor_body = self.roots.config(targets=documents, roster=[], cap=None,
                                          project=None,
                                          policy=gov_kit.TARGET["data_policy"],
                                          **over)
        if checkout is not None:
            governor_body["repo_checkout"] = str(checkout)
        raw = (hosts.GitHubHost(platform_double.github(platform_state), REPO,
                                principal=platform_double.APP)
               if dialect == "github"
               else hosts.BitbucketHost(platform_double.bitbucket(platform_state),
                                        REPO, principal="gov-bot"))
        family = adapters.Adapters(
            "item-receipts-test",
            durable_tracker.JsonTracker(str(self.tracker_path)), raw, None)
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

    def git_commit(self):
        """A real commit in a real checkout: Bitbucket states no tree, git proves it."""
        checkout = Path(tempfile.mkdtemp(prefix="t7h-checkout-"))
        self.addCleanup(shutil.rmtree, checkout, True)
        run = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(run + ["init", "-q", str(checkout)], check=True,
                       capture_output=True, timeout=120)
        (checkout / "one.txt").write_text("one", encoding="utf-8")
        subprocess.run(["git", "add", "one.txt"], cwd=str(checkout),
                       check=True, capture_output=True, timeout=120)
        subprocess.run(run + ["commit", "-qm", "the landed commit"],
                       cwd=str(checkout), check=True, capture_output=True,
                       timeout=120)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(checkout),
                             check=True, capture_output=True, text=True,
                             timeout=120).stdout.strip()
        return checkout, sha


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
        one, numbers = platform(merged=("step/" + LANE, "step/" + LANE2))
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


class Later(Base):
    def test_a_later_merge_does_not_move_the_first_ticket_s_receipts(self):
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        governor.run_tick()
        first = self.items()
        self.assertEqual([row["tree_hash"] for row in first], [TREE, TREE])
        landed = module.landed(governor, TICKET)[0]
        self.assertEqual((landed["head"], landed["tree"]), (HEAD, TREE))
        # a second ticket's PR merges on a newer commit, with its own tree
        one.branches["step/" + LANE2] = "d" * 40
        one.commits["d" * 40] = {"tree": "tree-two", "message": "a later change",
                                  "parents": [HEAD]}
        one.trees["tree-two"] = dict(one.trees[TREE])
        one.runs["run-two"] = {"sha": "d" * 40, "status": "completed",
                                "conclusion": "success",
                                "started_at": "2026-12-24T14:00:00Z",
                                "jobs": [{"name": "suites",
                                          "conclusion": "success"}]}
        number = one.add_pr("step/" + LANE2, BASE, "a later change", "")
        one.merge_now(number)
        self.ticket(key=TICKET2, branch="step/" + LANE2, lane=LANE2, number=number)
        governor.close()
        governor2 = self.governor(one, pairs=((TICKET, LANE), (TICKET2, LANE2)))
        report = governor2.run_tick()
        self.assertEqual(len(report.item_receipts["issued"]), 2,
                         report.item_receipts)
        after = self.items(TICKET)
        self.assertEqual([row["id"] for row in after],
                         [row["id"] for row in first])
        self.assertEqual([row["tree_hash"] for row in after], [TREE, TREE])
        self.assertEqual([row["artifact_hash"] for row in after],
                         [row["artifact_hash"] for row in first])
        landed = module.landed(governor2, TICKET)[0]
        self.assertEqual((landed["head"], landed["tree"]), (HEAD, TREE))
        second = self.items(TICKET2)
        self.assertEqual([row["tree_hash"] for row in second],
                         ["tree-two", "tree-two"])
        self.assertEqual([row["input_hash"] for row in second], ["d" * 40] * 2)



class Replace(Base):
    def events(self, ticket=TICKET):
        return [dict(seq=row["seq"], payload=json.loads(row["payload"]))
                for row in self.conn.execute(
                    "SELECT seq, payload FROM events WHERE entity_type='ticket' "
                    "AND entity_id=? ORDER BY seq", (ticket,))
                if "pr_number" in json.loads(row["payload"])]

    def test_a_closed_pr_is_replaced_by_the_one_open_pr_from_its_branch(self):
        one, _ = platform(merged=(), opened=())
        one.branches["step/" + LANE] = HEAD
        first = one.add_pr("step/" + LANE, BASE, "the first attempt", "")
        one.prs[first]["state"] = "closed"
        second = one.add_pr("step/" + LANE, BASE, "the second attempt", "")
        one.branches[BASE] = platform_double.BASE_SHA
        self.ticket(number=first)
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertIn("pr_not_merged",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertEqual(recorded["pr_number"], second)
        trail = self.events()
        self.assertEqual([one["payload"].get("pr_number") for one in trail],
                         [second])
        self.assertEqual(trail[-1]["payload"].get("replaces"), first)
        self.assertEqual(self.items(), [])

    def test_a_merged_pr_s_number_is_never_replaced(self):
        one, numbers = platform(merged=("step/" + LANE,))
        one.add_pr("step/" + LANE, BASE, "another attempt", "")
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(len(report.item_receipts["issued"]), 2,
                         report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertEqual(recorded["pr_number"], numbers["step/" + LANE])
        self.assertEqual([one for one in self.events()
                          if one["payload"].get("replaces")], [])

    def test_the_ledger_refuses_a_replacement_without_the_proof(self):
        self.ticket(number=1)
        with self.assertRaises(__import__("interfaces").InterfaceRefused) as caught:
            self.ledger.record_pr(self.conn, TICKET, 2, at=NOW)
        self.assertEqual(caught.exception.code, "illegal_transition")
        row = self.conn.execute("SELECT pr_number FROM tickets WHERE key=?",
                                (TICKET,)).fetchone()
        self.assertEqual(row["pr_number"], 1)
        replaced = self.ledger.record_pr(self.conn, TICKET, 2, at=NOW,
                                         was_closed_unmerged=True)
        self.assertEqual(replaced["pr_number"], 2)
        trail = self.events()
        self.assertEqual([one["payload"].get("pr_number") for one in trail],
                         [2])
        self.assertEqual(trail[-1]["payload"].get("replaces"), 1)

    def test_two_ticks_open_then_merged_is_the_ordinary_way(self):
        one, _ = platform(merged=(), opened=())
        one.branches["step/" + LANE] = HEAD
        number = one.add_pr("step/" + LANE, BASE, "the lane's change", "")
        one.branches[BASE] = platform_double.BASE_SHA
        self.ticket(number=None)
        governor = self.governor(one)
        first = governor.run_tick()
        self.assertIn("pr_not_merged",
                      [one["code"] for one in first.item_receipts["named"]],
                      first.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertEqual(recorded["pr_number"], number)
        self.assertEqual(self.items(), [])
        # the PR merges, on the head the branch already carries
        one.commits[HEAD]["tree"] = TREE
        one.merge_now(number)
        second = governor.run_tick()
        self.assertEqual(len(second.item_receipts["issued"]), 2,
                         second.item_receipts)
        self.assertEqual([row["tree_hash"] for row in self.items()],
                         [TREE, TREE])
        self.assertEqual([row["input_hash"] for row in self.items()],
                         [HEAD, HEAD])


class Read7(Base):
    """The adversarial read's two reproductions, as tests, on both hosts."""

    def test_f2_a_swapped_proof_cannot_close(self):
        """READ7-A 1: tick 2 names proof_changed; `_bind` must refuse, not close."""
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        governor.run_tick()
        self.assertEqual(len(self.items()), 2)
        # the ticket's Proof for item 2 is edited to another valid node
        self.bodies[TICKET] = body(["1: " + NODE_ONE, "2: " + NODE_ONE])
        self.flush()
        second = governor.run_tick()
        self.assertIn("proof_changed",
                      [one["code"] for one in second.item_receipts["named"]],
                      second.item_receipts)
        record = closure_record.ClosureRecord(
            self.ledger, governor.adapters.tracker, governor.register())
        answer, _why = module.items_for(governor, TICKET)
        items = [one["text"] for one in answer["items"]]
        with self.assertRaises(closure_record.RecordRefused) as caught:
            record._bind(TICKET, items, TREE, "RULE", None)
        self.assertEqual(caught.exception.code, "proof_changed")
        self.assertIn("set the ticket's Proof back", caught.exception.detail)
        self.assertIn("land the branch again", caught.exception.detail)

    def test_is_current_says_the_same_for_a_record_whose_proof_moved(self):
        # a real tick's receipt, and a stand-in record that binds it: is_current
        # asks the store the same question `_bind` asks
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        governor.run_tick()
        second = closure_record.canonical_text(ITEM_TWO)
        row = [one for one in self.items()
               if one["acceptance_item"] == second][0]

        class Item:
            def __init__(self, item, text, receipt_id, observed):
                self.item = item
                self.text_hash = closure_store.item_text_hash(text)
                self.receipt_id, self.observed = receipt_id, observed

        class Record:
            verdict_id = ""
            waiver_ids = ("W-1",)
            items = []

        text = body(PROOF)
        record = Record()
        record.acceptance_text_hash = closure_store.item_text_hash(
            closure_record.acceptance_text(text))
        record.items = [Item("A2", second, row["id"], row["artifact_hash"])]
        conn = self.conn
        ok, why = closure_record.is_current(record, text, None, conn=conn)
        self.assertTrue(ok, why)
        # the Proof moves: the same record is not current, and says the way out
        moved = body(["1: " + NODE_ONE, "2: " + NODE_ONE])
        record.acceptance_text_hash = closure_store.item_text_hash(
            closure_record.acceptance_text(moved))
        ok, why = closure_record.is_current(record, moved, None, conn=conn)
        self.assertFalse(ok)
        self.assertIn("land the branch again", why)

    def test_a_comment_on_an_old_merged_pr_does_not_make_it_young(self):
        """Lead 3: Bitbucket's `updated_on` is the last comment's; the merge
        time is the merge commit's own date, compared as a time."""
        checkout, head = self.git_commit()
        one, _ = platform(merged=(), opened=(), head=head)
        one.branches["step/" + LANE] = head
        old = one.add_pr("step/" + LANE, BASE, "an older ticket's change", "")
        one.merge_now(old, merged_at="2026-12-01T00:00:00Z")
        # a comment written today moves Bitbucket's updated_on, not the merge
        one.prs[old]["touched_on"] = NOW
        self.ticket(number=None)
        governor = self.governor(one, dialect="bitbucket", checkout=checkout)
        report = governor.run_tick()
        self.assertIn("not_landed",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        self.assertEqual(self.items(), [])

    def _f10(self, dialect):
        self.ticket(number=None)
        checkout, head = (self.git_commit() if dialect == "bitbucket"
                          else (None, HEAD))
        one, _ = platform(merged=("step/" + LANE,), head=head)
        governor = self.governor(one, dialect=dialect, checkout=checkout)
        report = governor.run_tick()
        self.assertEqual(report.refused, {}, report.refused)
        self.assertEqual(len(report.item_receipts["issued"]), 2,
                         report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertIsNotNone(recorded["pr_number"], dialect)
        self.assertTrue(self.items(), dialect)
        for row in self.items():
            self.assertEqual(len(row["input_hash"]), 40, (dialect, row))
            self.assertEqual(row["input_hash"], head)

    def test_f10_github_a_pr_merged_before_a_tick_is_still_landed(self):
        """READ7-A 2: merged before any tick saw it open — found, recorded, receipted."""
        self._f10("github")

    def test_f10_bitbucket_a_pr_merged_before_a_tick_is_still_landed(self):
        """The same on Bitbucket: its own MERGED word and its short merge hash."""
        self._f10("bitbucket")

    def test_the_full_commit_is_stored_from_a_short_one(self):
        """READ7-A 4: Bitbucket states twelve characters; the row names forty."""
        checkout, head = self.git_commit()
        one, numbers = platform(head=head)
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one, dialect="bitbucket", checkout=checkout)
        report = governor.run_tick()
        self.assertEqual(len(report.item_receipts["issued"]), 2,
                         report.item_receipts)
        for row in self.items():
            self.assertEqual(len(row["input_hash"]), 40, row)
            self.assertEqual(row["input_hash"], head)
            self.assertEqual(row["provider_id"].split("@")[0],
                             platform_double.RUN_ONE)
        landed = module.landed(governor, TICKET)[0]
        self.assertEqual((len(landed["merge"]), landed["merge"]), (40, head))
        # one commit, one tree: the short and the full spelling prove one tree
        self.assertEqual(landed["tree"], self.items()[0]["tree_hash"])

    def test_a_declined_pr_on_bitbucket_is_closed_without_merge(self):
        one, _ = platform(merged=(), opened=())
        one.branches["step/" + LANE] = HEAD
        first = one.add_pr("step/" + LANE, BASE, "the first attempt", "")
        one.prs[first]["state"] = "closed"        # Bitbucket answers DECLINED
        second = one.add_pr("step/" + LANE, BASE, "the second attempt", "")
        self.ticket(number=first)
        governor = self.governor(one, dialect="bitbucket")
        report = governor.run_tick()
        self.assertIn("pr_not_merged",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertEqual(recorded["pr_number"], second)
        self.assertEqual(self.items(), [])

    def test_a_branch_name_used_again_by_an_older_ticket_is_not_counted(self):
        one, _ = platform(merged=(), opened=())
        one.branches["step/" + LANE] = HEAD
        old = one.add_pr("step/" + LANE, BASE, "an older ticket's change", "")
        one.merge_now(old, merged_at="2026-12-01T00:00:00Z")
        # the ticket starts after the older merge; a second PR merges now
        one.branches["step/" + LANE] = "e" * 40
        one.commits["e" * 40] = {"tree": TREE, "message": "this ticket's change",
                                 "parents": [HEAD]}
        one.runs["run-e"] = {"sha": "e" * 40, "status": "completed",
                             "conclusion": "success",
                             "started_at": "2026-12-28T00:00:00Z",
                             "jobs": [{"name": "suites", "conclusion": "success"}]}
        fresh = one.add_pr("step/" + LANE, BASE, "this ticket's change", "")
        one.merge_now(fresh, merged_at="2026-12-28T00:00:00Z")
        self.ticket(number=None)
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(len(report.item_receipts["issued"]), 2,
                         report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertEqual(recorded["pr_number"], fresh)

    def test_two_merged_prs_after_the_start_are_ambiguous(self):
        one, _ = platform(merged=(), opened=())
        one.branches["step/" + LANE] = HEAD
        first = one.add_pr("step/" + LANE, BASE, "one", "")
        one.merge_now(first, merged_at="2026-12-27T00:00:00Z")
        one.branches["step/" + LANE] = "e" * 40
        one.commits["e" * 40] = {"tree": TREE, "message": "two", "parents": [HEAD]}
        second = one.add_pr("step/" + LANE, BASE, "two", "")
        one.merge_now(second, merged_at="2026-12-28T00:00:00Z")
        self.ticket(number=None)
        report = self.governor(one).run_tick()
        self.assertIn("pr_ambiguous",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertIsNone(recorded["pr_number"])
        self.assertEqual(self.items(), [])


class DoneLine(Base):
    """The real way: a record issued, the ask, a moved Proof, no Done."""

    RULE = "the owner's rule, verbatim"

    def witnessed(self):
        """A governor with item receipts, a record over them, and the ask."""
        one, numbers = platform()
        self.ticket(text=body(["1: " + NODE_ONE, "2: " + AT_A,
                               "RULE: " + NODE_ONE],
                              items=(ITEM_ONE, ITEM_TWO, self.RULE)),
                    number=numbers["step/" + LANE])
        governor = self.governor(one)
        # the owner's rule is recorded before the tick: the producer finds a
        # rule by its words in the ticket, so the RULE line has an item to bind
        register = governor.register()
        register.record_ruling(ifc.Ruling(
            ruling_id="RU-1", kind="owner_rule", text=self.RULE, text_hash="",
            author_kind="owner", source_id="github:comment:1"))
        register.record_definitional(ifc.DefinitionalRuling(
            ruling_id="RU-1", question="what the rule means",
            owner_verbatim=self.RULE, candidates=("as written", "as summarised"),
            measurement_script="scripts/measure_example.py",
            measurement_script_sha256="0" * 64,
            measurement_script_commit="a" * 40))
        governor.run_tick()
        self.assertEqual(len(self.items()), 3, self.items())
        closure_record._scene_verdict(self.ledger, VERDICT)
        records = closure_record.ClosureRecord(
            self.ledger, governor.adapters.tracker, register)
        issued = records.issue(TICKET, HEAD, TREE, "RU-1",
                               verdict_id=VERDICT["id"],
                               residual=closure_record.scene_residual(()),
                               at=NOW)
        return governor, records, issued

    def test_a_swapped_proof_withdraws_the_ask_and_never_closes(self):
        import done_ask
        import gov.owner_channel as owner_channel
        governor, records, issued = self.witnessed()
        page = owner_channel.done_page(governor, TICKET, issued.record)
        self.assertIn("May %s be marked done?" % TICKET, page)
        self.assertIn(done_ask.done_line(TICKET, issued.record.record_hash), page)
        # the store is not optional: without it nobody re-read the Proof
        with self.assertRaises(TypeError):
            closure_record.is_current(
                issued.record,
                governor.tracker.read_ticket(TICKET).body or "", None)
        with self.assertRaises(ValueError):
            closure_record.is_current(
                issued.record,
                governor.tracker.read_ticket(TICKET).body or "", None,
                conn=None)
        # the Proof for item 2 is edited to another valid node
        moved_body = body(["1: " + NODE_ONE, "2: " + NODE_ONE,
                           "RULE: " + NODE_ONE],
                          items=(ITEM_ONE, ITEM_TWO, self.RULE))
        self.bodies[TICKET] = moved_body
        self.flush()
        # the ask is withdrawn: no page at all, and the reason is nameable
        self.assertEqual(owner_channel.done_page(governor, TICKET,
                                                issued.record), "")
        ok, why = closure_record.is_current(issued.record, moved_body, None,
                                            conn=self.conn)
        self.assertFalse(ok)
        self.assertIn("land the branch again", why)
        # and the record cannot be issued again on the moved Proof
        with self.assertRaises(closure_record.RecordRefused) as caught:
            records.issue(TICKET, HEAD, TREE, "RU-1",
                          verdict_id=VERDICT["id"],
                          residual=closure_record.scene_residual(()), at=NOW)
        self.assertEqual(caught.exception.code, "proof_changed")

    def test_a_receipt_the_store_no_longer_holds_is_not_current(self):
        """The store is append-only, so a row it does not hold is the record
        that names one — the same question, asked of the same store."""
        governor, records, issued = self.witnessed()
        record = closure_store.Record(**issued.record.as_dict())
        items = [dict(one) for one in record.items]
        items[0]["receipt_id"] = "R-IT-DEMO-11-gone"
        record.items = tuple(items)
        ok, why = closure_record.is_current(
            record, body(["1: " + NODE_ONE, "2: " + AT_A,
                          "RULE: " + NODE_ONE],
                         items=(ITEM_ONE, ITEM_TWO, self.RULE)),
            None, conn=self.conn)
        self.assertFalse(ok)
        self.assertIn("no longer holds", why)


if __name__ == "__main__":
    unittest.main()


class Landing(Base):
    """Landed is one thing: a PR from this branch, merged, in the base's head."""

    def test_a_fresh_branch_without_commits_is_not_landed(self):
        one, _ = platform(merged=())
        one.branches["step/new"] = platform_double.BASE_SHA
        self.ticket(branch="step/new", number=None)
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(report.item_receipts["issued"], [],
                         report.item_receipts)
        self.assertIn("not_landed",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        self.assertEqual(self.items(), [])

    def test_a_closed_unmerged_pr_is_not_landed(self):
        one, numbers = platform(merged=(), opened=("step/" + LANE,))
        one.prs[numbers["step/" + LANE]]["state"] = "closed"
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertIn("not_landed",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        self.assertEqual(self.items(), [])

    def test_an_open_pr_records_its_number_and_is_not_landed(self):
        one, numbers = platform(merged=(), opened=("step/" + LANE,))
        self.ticket(number=None)
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertIn("pr_not_merged",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertEqual(recorded["pr_number"], numbers["step/" + LANE])
        self.assertEqual(self.items(), [])

    def test_a_second_pr_from_the_same_branch_does_not_move_the_ticket(self):
        one, numbers = platform(merged=("step/" + LANE,),
                                opened=("step/" + LANE + "-again",))
        # a second pull request from the same branch name, opened afterwards
        second = one.add_pr("step/" + LANE, BASE, "a second attempt", "")
        self.assertNotEqual(second, numbers["step/" + LANE])
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(len(report.item_receipts["issued"]), 2,
                         report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertEqual(recorded["pr_number"], numbers["step/" + LANE])
        self.assertEqual(len(self.items()), 2)

    def test_two_open_prs_from_one_branch_are_not_guessed_between(self):
        one, _ = platform(opened=())
        one.branches["step/" + LANE] = HEAD
        one.add_pr("step/" + LANE, BASE, "one", "")
        one.add_pr("step/" + LANE, BASE, "two", "")
        self.ticket(number=None)
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertIn("pr_ambiguous",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        recorded = self.conn.execute(
            "SELECT pr_number FROM tickets WHERE key=?", (TICKET,)).fetchone()
        self.assertIsNone(recorded["pr_number"])
        self.assertEqual(self.items(), [])

    def test_a_base_moved_back_is_not_landed(self):
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])
        governor = self.governor(one)
        governor.run_tick()
        self.assertEqual(len(self.items()), 2)
        # the base is moved back to before the merge: the merge is not in it
        one.branches[BASE] = platform_double.BASE_SHA
        governor.run_tick()
        answer, why = module.landed(governor, TICKET)
        self.assertIsNone(answer)
        self.assertEqual(why["code"], "not_in_base")

    def merged_without_a_merge_commit(self, base_has_head=True):
        """Bitbucket, a merged PR that states no merge commit (a fast-forward or
        a squash: the platform's own answer, `merge_commit: null`)."""
        checkout, head = self.git_commit()
        one, _ = platform(merged=(), opened=(), head=head)
        one.branches["step/" + LANE] = head
        number = one.add_pr("step/" + LANE, BASE, "the lane's change", "")
        one.prs[number] = dict(one.prs[number], state="merged", merge_sha=None,
                               merged_at=NOW)
        if head in one.commits:
            one.commits[head]["date"] = NOW
        if base_has_head:
            one.branches[BASE] = head       # a fast-forward: the head landed
        else:
            squash = "c" * 40               # a squash: a commit the PR never names
            one.commits[squash] = {"tree": TREE, "message": "squashed",
                                   "parents": [platform_double.BASE_SHA]}
            one.branches[BASE] = squash
        self.ticket(number=number)
        governor = self.governor(one, dialect="bitbucket", checkout=checkout,
                                 page_ticket=TICKET)
        return one, governor, head, number

    def test_a_merged_pr_without_a_merge_commit_is_the_head_the_base_holds(self):
        """READ7-D F1's first shape: `closed_by` is an account, never a commit."""
        one, governor, head, number = self.merged_without_a_merge_commit()
        report = governor.run_tick()
        self.assertEqual(report.item_receipts["named"], [], report.item_receipts)
        self.assertEqual(len(report.item_receipts["issued"]), 2,
                         report.item_receipts)
        answer, why = module.landed(governor, TICKET)
        self.assertIsNone(why)
        # the landed commit is the pull request's own head, the one the base took
        self.assertEqual(answer["merge"], head)
        self.assertEqual(self.items()[0]["input_hash"], head)

    def test_a_squash_states_no_landed_commit_and_pages_once(self):
        """F1's second shape: merged, no merge commit, and the base lacks the
        head. The reason says that, and the owner hears it once."""
        one, governor, head, number = self.merged_without_a_merge_commit(
            base_has_head=False)
        first = governor.run_tick()
        codes = [one["code"] for one in first.item_receipts["named"]]
        self.assertIn("merge_commit_unstated", codes, first.item_receipts)
        self.assertNotIn("pr_not_merged", codes, first.item_receipts)
        detail = [one["detail"] for one in first.item_receipts["named"]
                  if one["code"] == "merge_commit_unstated"][0]
        self.assertIn("does not contain its head", detail)
        self.assertEqual(self.items(), [])
        paged = [one for one in first.pages
                 if one.get("code") == "merge_commit_unstated"]
        self.assertEqual(len(paged), 1, first.pages)
        tracker = durable_tracker.JsonTracker(str(self.tracker_path))
        posted = tracker.page_comments(TICKET)
        self.assertEqual(len(posted), 1, posted)
        self.assertIn("stands still", str(posted[0].get("body") or ""))
        # the same stall on the next tick: named again, and still one page
        second = governor.run_tick()
        self.assertIn("merge_commit_unstated",
                      [one["code"] for one in second.item_receipts["named"]])
        again = durable_tracker.JsonTracker(str(self.tracker_path))
        self.assertEqual(len(again.page_comments(TICKET)), 1)

    def test_a_lane_started_in_this_tick_asks_no_pull_request(self):
        """The start tick's one wasted call: nothing of a lane that began now
        can have landed, so neither the open nor the merged list is read."""
        one, _ = platform(merged=(), opened=())
        self.ticket(number=None)
        governor = self.governor(one)
        before = len(one.calls)
        answer, why = module.landed(governor, TICKET,
                                    started=module.started_lanes(
                                        type("R", (), {"dispatch": {"started": [
                                            {"lane": LANE, "target": "t-" + LANE}]}})()))
        self.assertIsNone(answer)
        self.assertEqual(why["code"], "not_landed")
        self.assertIn("started in this tick", why["detail"])
        self.assertEqual(len(one.calls), before,
                         "a started lane's landing question makes no call")
        started = module.started_lanes(
            type("R", (), {"dispatch": {"started": [{"lane": LANE}]}})())
        self.assertEqual(started, {LANE})
        self.assertEqual(module.started_lanes(None), set())


class Nodes(Base):
    """A direct node names a method, and a skipped one proves nothing."""

    def run_body(self, proof):
        one, numbers = platform()
        self.ticket(text=body(proof), number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        return report, greeting if False else None

    def named(self, report):
        return [one["code"] for one in report.item_receipts["named"]]

    def test_a_file_alone_is_refused_by_name(self):
        one, numbers = platform()
        self.ticket(text=body(["1: core/tests/test_at_a.py", "2: " + AT_A]),
                    number=numbers["step/" + LANE])
        report = self.governor(one).run_tick()
        self.assertIn("test_no_method", self.named(report), report.item_receipts)
        self.assertEqual([row["acceptance_item"] for row in self.items()],
                         [closure_record.canonical_text(ITEM_TWO)])

    def test_a_class_alone_is_refused_by_name(self):
        one, numbers = platform()
        self.ticket(text=body(["1: core/tests/test_at_a.py::Case", "2: " + AT_A]),
                    number=numbers["step/" + LANE])
        report = self.governor(one).run_tick()
        self.assertIn("test_no_method", self.named(report), report.item_receipts)

    def test_a_skipped_test_proves_nothing(self):
        one, numbers = platform()
        self.ticket(text=body(["1: core/tests/test_at_a.py::Case.test_skipped",
                               "2: " + AT_A]),
                    number=numbers["step/" + LANE])
        report = self.governor(one).run_tick()
        self.assertIn("test_skipped", self.named(report), report.item_receipts)
        self.assertEqual([row["acceptance_item"] for row in self.items()],
                         [closure_record.canonical_text(ITEM_TWO)])

    def test_an_expected_failure_proves_nothing(self):
        one, numbers = platform()
        self.ticket(text=body(["1: core/tests/test_at_a.py::Case.test_xfail",
                               "2: " + AT_A]),
                    number=numbers["step/" + LANE])
        report = self.governor(one).run_tick()
        self.assertIn("test_expected_failure", self.named(report),
                      report.item_receipts)

    def test_a_test_in_a_skipped_class_proves_nothing(self):
        one, numbers = platform()
        self.ticket(text=body(
            ["1: core/tests/test_at_a.py::Skipped.test_inside",
             "2: " + AT_A]), number=numbers["step/" + LANE])
        report = self.governor(one).run_tick()
        self.assertIn("test_skipped", self.named(report), report.item_receipts)

    def test_a_read_that_is_not_a_404_is_unreadable_and_writes_nothing(self):
        one, numbers = platform()
        self.ticket(number=numbers["step/" + LANE])

        inner = hosts.GitHubHost(platform_double.github(one), REPO,
                                 principal=platform_double.APP)

        class Broken:
            def __init__(self):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def read_blob(self, rev, path):
                if path == "core/tests/test_at_a.py":
                    raise __import__("interfaces").InterfaceRefused(
                        "CodeHost", "read_blob", "adapter_unknown",
                        "the connection said nothing")
                return self._inner.read_blob(rev, path)

        body_doc = self.roots.config(
            targets=[dict(gov_kit.TARGET, key="t-" + LANE, lane=LANE, repo=REPO,
                          tracker_ticket=TICKET, base_ref=BASE,
                          selection={"keys": [TICKET]})],
            roster=[], cap=None, project=None,
            policy=gov_kit.TARGET["data_policy"])
        family = adapters.Adapters(
            "item-receipts-broken", durable_tracker.JsonTracker(
                str(self.tracker_path)), Broken(), None)
        governor = tick_module.Governor(body_doc, adapters=family)
        self.addCleanup(governor.close)
        report = governor.run_tick()
        self.assertIn("blob_unreadable", self.named(report),
                      report.item_receipts)
        self.assertEqual(self.items(), [])


class Rule(Base):
    def test_a_rule_line_without_a_definitional_ruling_is_named(self):
        one, numbers = platform()
        self.ticket(text=body(["1: " + NODE_ONE, "RULE: " + AT_A]),
                    number=numbers["step/" + LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertIn("proof_unknown_item",
                      [one["code"] for one in report.item_receipts["named"]],
                      report.item_receipts)
        self.assertEqual(len(self.items()), 1, self.items())
        self.assertEqual(self.items()[0]["acceptance_item"],
                         closure_record.canonical_text(ITEM_ONE))
