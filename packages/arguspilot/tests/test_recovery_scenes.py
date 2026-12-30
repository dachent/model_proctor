#!/usr/bin/env python3
"""PLN-3#1's recovery list: the two scenes that only lived inside the mission.

The plan's R096 names the boundaries the harness keeps, and PLN-3#1 lists five
recovery scenes: the owner's chosen states, a stale restore, a plan edited by
two at once, a CI repair, a session resumed after compaction. Three of them have
their own node elsewhere (`test_ops_restore`'s drill for the stale restore,
`test_gov_compaction` for the resume; the owner's chosen states are the first
live sprint's, R16, and no fixture can choose them for him). Two were pinned
only as states inside the ten-minute mission: a plan edited while the harness
publishes, and a red head and its repair. These two nodes run those states alone,
so a red one names the scene instead of the mission.

Red without its rule: take the `plan_home.OWNER`/`STRANGER` branch out of
`core/plan_publish.publish`, or take the receipt check out of the bar's required
run, and the matching node below goes red.
"""
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot"),
              str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import mission_runner  # noqa: E402
import test_gov_bar_final as bar_world  # noqa: E402


def one_state(state_id, host="github"):
    """One mission state, alone, on the mission's own store and doubles."""
    out = tempfile.mkdtemp(prefix="bvh-recovery-")
    report = mission_runner.run(only=[state_id], host_variant=host, out=out)
    states = report.get("states") or []
    assert len(states) == 1, report
    return states[0]


class PlanEditedByTwoAtOnce(unittest.TestCase):
    """PLN-3: a tracker edit race loses no content and makes no false publish."""

    def test_the_owners_publish_between_the_read_and_ours_loses_nothing(self):
        state = one_state("plan-publish")
        reading = state.get("reading") or {}
        self.assertTrue(state.get("ok"), json.dumps(reading, default=str)[:1500])
        # the harness's publish over a home that holds the owner's text is a
        # conflict, and it posts nothing (the owner's comment count is unmoved)
        self.assertEqual(str(reading.get("owner_publish")).upper(), "CONFLICT",
                         reading)
        self.assertEqual(reading.get("owner_comments", [None, None])[0],
                         reading.get("owner_comments", [None, None])[1],
                         "a publish over the owner's plan wrote a comment")
        self.assertTrue(reading.get("owner_same_digest"),
                        "the owner's plan text moved")


class ARepairedHead(unittest.TestCase):
    """R096's "CI failure (repair)": red is never approved, the repair is."""

    def test_a_red_head_is_not_approved_and_its_repair_is(self):
        state = one_state("bar-repair")
        reading = state.get("reading") or {}
        # the per-dialect facts first: a red head that is approved is named as
        # that, not as "the state failed", and a refusal only for a missing
        # receipt is not a red head (its own codes say why)
        for dialect in ("github", "bitbucket"):
            one = (reading.get("dialects") or {}).get(dialect) or {}
            red = (one.get("red") or {})
            self.assertFalse(red.get("sees", {}).get("approved", False),
                             "the red head was approved on %s" % (dialect,))
            codes = list(red.get("prs") or ())
            self.assertIn("run_not_success", codes,
                          "%s: the red head was refused, but not for its run: "
                          "%r" % (dialect, codes))
            self.assertIn("job_not_success", codes,
                          "%s: the red head was refused, but not for its job: "
                          "%r" % (dialect, codes))
        self.assertTrue(state.get("ok"), json.dumps(reading, default=str)[:1500])
        for dialect in ("github", "bitbucket"):
            one = (reading.get("dialects") or {}).get(dialect) or {}
            self.assertTrue((one.get("repaired") or {}).get("sees", {}).get(
                "approved", False),
                "the repaired head was not approved on %s" % (dialect,))
            receipt = (one.get("receipt") or [{}])[0]
            self.assertEqual(receipt.get("terminal_status"), "passed",
                             "%s: the approval does not stand on a passed "
                             "receipt at the repaired tree" % (dialect,))


class AReceiptAtTheHeadThatDidNotPass(unittest.TestCase):
    """R096's repair boundary: a head's receipt there, and not a pass.

    Two readings of one store. The first asks the bar's own reader
    (`bar_hook._receipts_reader`): the refusal must name the status the row
    carries. The second carries the same store to the surface —
    `bar.decision.decide` over the bar's real adapters on both hosts — where the
    answer must be `approved == False` with `receipt_missing`: a list from an
    inner reader is not a decision.
    """

    def test_the_bar_refuses_it_by_the_status_the_row_carries(self):
        import bar_hook
        import interfaces as ifc
        import ledger as ledger_module
        import receipt_store
        import receipts as receipts_module

        root = Path(tempfile.mkdtemp(prefix="bvh-receipt-"))
        self.addCleanup(shutil.rmtree, str(root), True)
        ledger = ledger_module.Ledger.create(root / "control.db")
        self.addCleanup(ledger.close)
        conn = ledger.connection()
        ledger.create_ticket(conn, "PROJ-1", "an invented ticket")
        tree = "a" * 40
        receipt_store.ReceiptStore(ledger).issue(ifc.Receipt(
            receipt_id="receipt-failed-1", ticket_key="PROJ-1",
            acceptance_item=receipts_module.ITEM, assignment_id="a-1",
            provider_kind="code_host_run", provider_id="run-1",
            origin="code_host_run", input_hash="b" * 64, artifact_hash="c" * 64,
            tree_hash=tree, observed_tree_hash=tree,
            terminal_status="failed", verified_tree=tree, issued_by="governor",
            issued_at="2026-12-29T00:00:00Z"))
        read = bar_hook._receipts_reader(None, conn, ledger=ledger, host=None,
                                         trees=lambda pr: tree)
        refusals = read(types.SimpleNamespace(head_sha="d" * 40))
        self.assertEqual(len(refusals), 1, refusals)
        self.assertEqual(refusals[0].code, "receipt_missing", refusals[0])
        self.assertIn("'failed'", str(refusals[0].detail),
                      "the refusal does not name the status the row carries: %r"
                      % (refusals[0].detail,))


class TheReceiptOnTheBarsSurface(unittest.TestCase):
    """The same store through `bar.decision.decide`, on both real adapters.

    The bed is the bar's own (`test_gov_bar_final.GreenTicks`: a real control
    store, the tape hosts that answer as the platform does, and `build()` the
    governor uses), taken as a helper so only this node's reading runs. One
    receipt at the head's tree whose terminal status is `failed` — the decision
    must be `approved == False` and carry `receipt_missing` on GitHub **and**
    Bitbucket.
    """

    def world(self):
        """The bar's bed, owned by this test's cleanups."""
        helper = bar_world.GreenTicks(
            "test_one_green_pr_on_github_ending_in_one_approval")
        helper.setUp()
        self.addCleanup(helper._tidy)
        bed = helper.bed()
        self.addCleanup(bed._tidy)
        return helper, bed

    def test_a_failed_receipt_is_not_approved_on_either_host(self):
        import bar_hook
        import decision
        import suite

        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                helper, bed = self.world()
                bed.receipt("tree-head", status="failed")
                built = helper.github() if dialect == "github" \
                    else helper.bitbucket()
                adapter = built[0] if isinstance(built, tuple) else built
                body = helper.body(bed, adapter)
                if dialect == "bitbucket":
                    body["sprint"] = "s2"
                    self._ab(bed)
                hook = bar_hook.build({"bar": body}, host=adapter, conn=bed.conn,
                                      writer=suite.Writer(), ledger=bed.conn)
                stores = decision.Stores(
                    diff=adapter.changed_paths, tested_tree=hook.trees,
                    receipts=hook.receipts, rulings=hook.rulings,
                    accounts=hook.accounts, texts=hook._texts,
                    check_authors=hook.check_authors)
                answer = decision.decide(adapter, 1, stores,
                                         cfg={"contains": None})
                self.assertFalse(answer.approved, answer.as_dict())
                self.assertIn("receipt_missing", answer.codes,
                              answer.as_dict())

    def _ab(self, bed):
        """The A/B record that states a Bitbucket head's tested tree."""
        for number, arm, tree in ((1, "A", "tree-main"), (2, "A", "tree-main"),
                                  (3, "B", "tree-head")):
            bed.conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
                ("A-%d" % number if arm == "A" else "B-1", arm, "s2",
                 1 if number != 2 else 2, tree, "m" * 64, "complete"))
        bed.conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "compared_paths, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("V-1", "s2", "A-1", "A-2", "B-1", "tree-main", "tree-head", 1,
             "PASS", 1, json.dumps([]), "2026-12-24T10:00:00Z"))
        bed.conn.commit()


if __name__ == "__main__":
    unittest.main()