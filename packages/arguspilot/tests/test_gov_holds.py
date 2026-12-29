#!/usr/bin/env python3
"""gov/hold_eval.py: the owner holds evaluated every tick (S7a P2).

AC10 (a hold released in one tick when its predicates are met, and non-gated
lead work dispatched during the hold) and table 5.1 row 644 (a hold without a
release predicate is refused, and lead work runs).

The register is the real one (`core/grant_register.py` on a temporary
`control.db`); the hold is placed with the source id an owner comment would
carry, and the predicates are the closed vocabulary's.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_holds.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import grant_register  # noqa: E402
import hold_eval  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import at_receipts  # noqa: E402
import receipt_store  # noqa: E402
import targets as targets_module  # noqa: E402

NOW = "2026-12-24T10:00:00"          # the register's own spelling, UTC
LATE = "2026-12-24T10:00:00+00:00"   # the governor's zoned spelling


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.store_ledger = ledger_module.Ledger(conn=self.conn)
        self.register = grant_register.AuthorityRegister(
            self.store_ledger, clock=lambda: NOW)

    def hold(self, scope, predicates, source="github:comment:1"):
        return self.register.place_hold(scope, "why", source, predicates)


class Release(Base):
    """AC10: one tick releases, and lead work still runs."""

    def test_one_tick_releases_and_lead_work_still_runs(self):
        """Red when release takes two ticks, gated work runs, or lead work waits."""
        hold = self.hold("PROJ-1", (ifc.HoldPredicate("ticket_status",
                                                      ticket_key="PROJ-1",
                                                      ticket_state="DONE"),))
        self.assertEqual(hold.state, "held")
        before = hold_eval.active(self.register)
        free, held = hold_eval.lead_work(before, [{"key": "PROJ-1"},
                                                  {"key": "PROJ-2"}])
        self.assertEqual([row["key"] for row in free], ["PROJ-2"])
        self.assertEqual([row["key"] for row in held], ["PROJ-1"])

        body = hold_eval.evaluate(self.register,
                                  {"now": NOW,
                                   "ticket_status": {"PROJ-1": "DONE"}})
        self.assertEqual([row["hold_id"] for row in body["released"]],
                         [hold.hold_id], body)
        self.assertEqual(body["still_held"], [])
        self.assertEqual(hold_eval.active(self.register), [])
        free, held = hold_eval.lead_work(hold_eval.active(self.register),
                                         [{"key": "PROJ-1"}, {"key": "PROJ-2"}])
        self.assertEqual([row["key"] for row in free], ["PROJ-1", "PROJ-2"])
        self.assertEqual(held, [])

    def test_an_unmet_predicate_keeps_the_hold_and_the_work_waits(self):
        hold = self.hold("PROJ-1", (ifc.HoldPredicate("ticket_status",
                                                      ticket_key="PROJ-1",
                                                      ticket_state="DONE"),))
        body = hold_eval.evaluate(self.register, {"now": NOW,
                                                  "ticket_status":
                                                      {"PROJ-1": "CODING"}})
        self.assertEqual(body["released"], [])
        self.assertEqual([row["hold_id"] for row in body["still_held"]],
                         [hold.hold_id])
        free, held = hold_eval.lead_work(hold_eval.active(self.register),
                                         [{"key": "PROJ-1"}])
        self.assertEqual(free, [])
        self.assertEqual(held[0]["hold_id"], hold.hold_id)


class Recorded(Base):
    """AUT-1: `at_green` is the governor's recorded pass, and the tick releases on it."""

    AT = "AT-holdeval-1"

    def setUp(self):
        super().setUp()
        self.gov = self.governor()
        self.gov_ledger = self.gov.store()
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM tickets WHERE key='PROJ-1'").fetchone(),
            "the receipt names a ticket the store holds")
        self.receipts = receipt_store.ReceiptStore(self.gov_ledger)
        self.target = targets_module.read(gov_kit.TARGET)
        self.tree = "t-1"
        self.landed(self.tree)

    def landed(self, tree, verdict="passed"):
        """The record `gov/at_receipts.py` keeps: the tree that is landed now."""
        return at_receipts.record_landed(
            self.gov_ledger, self.conn, self.target.repo, self.target.base_ref,
            head="h" * 40, tree=tree, digest="d-" + tree, verdict=verdict,
            complete=True, at="2026-12-24T10:00:00Z")

    def receipt(self, status="passed", at=None):
        passed = status == "passed"
        return self.receipts.issue(ifc.Receipt(
            receipt_id="R-AT-1", ticket_key="PROJ-1",
            acceptance_item=self.AT, assignment_id="A-1",
            provider_kind="command", provider_id="cmd-1", origin="governor",
            input_hash="in", artifact_hash="art", tree_hash="t-1",
            observed_tree_hash="t-1", terminal_status=status,
            verified_tree="t-1" if passed else "t-0", issued_by="governor",
            issued_at=NOW, usage_state="unknown", evidence_hash="ev"))

    def hold(self, at_id=None):
        return self.gov.register().place_hold(
            "PROJ-1", "wait for the acceptance item", "github:comment:1",
            (ifc.HoldPredicate("at_green", at_id=at_id or self.AT),))

    def test_a_recorded_pass_at_the_landed_tree_releases_in_one_evaluate(self):
        """Red when the fact is NOT_IMPLEMENTED, or a tree's pass is not read.

        The tick's own proof (a receipt written by `gov/at_receipts.py` and the
        hold released on the next tick) is `test_gov_at_receipts.py`; here the
        register, the record and the receipt are the only moving parts.
        """
        hold = self.hold()
        self.receipt("passed")
        facts_map, unreadable = hold_eval.facts(
            self.gov, hold_eval.active(self.gov.register()))
        self.assertEqual(facts_map["at_green"], {self.AT: True}, unreadable)
        body = hold_eval.evaluate(self.gov.register(), facts_map)
        self.assertEqual([row["hold_id"] for row in body["released"]],
                         [hold.hold_id], body)
        self.assertEqual(hold_eval.active(self.gov.register()), [])
        free, held = hold_eval.lead_work(
            hold_eval.active(self.gov.register()), [{"key": "PROJ-1"}])
        self.assertEqual([row["key"] for row in free], ["PROJ-1"])

    def test_a_red_tree_after_a_green_one_is_not_green(self):
        """The landed tree is the question: a pass on another tree is not a pass here."""
        hold = self.hold()
        self.receipt("passed")
        self.landed("t-2", verdict="failed")
        facts_map, unreadable = hold_eval.facts(
            self.gov, hold_eval.active(self.gov.register()))
        self.assertEqual(facts_map["at_green"], {self.AT: False}, unreadable)
        body = hold_eval.evaluate(self.gov.register(), facts_map)
        self.assertEqual(body["released"], [])
        self.assertEqual([row["hold_id"] for row in body["still_held"]],
                         [hold.hold_id])
        # a revert to the tree with the pass is green again
        self.landed(self.tree, verdict="passed")
        facts_map, _ = hold_eval.facts(
            self.gov, hold_eval.active(self.gov.register()))
        self.assertEqual(facts_map["at_green"], {self.AT: True})

    def test_no_receipt_is_not_green_and_the_hold_stays(self):
        """A read store with no pass is False, not unknown: the hold is kept."""
        hold = self.hold()
        facts_map, unreadable = hold_eval.facts(
            self.gov, hold_eval.active(self.gov.register()))
        self.assertEqual(facts_map["at_green"], {self.AT: False})
        self.assertEqual([one for one in unreadable
                          if one.get("fact") == "at_green"], [])
        body = hold_eval.evaluate(self.gov.register(), facts_map)
        self.assertEqual(body["released"], [])
        self.assertEqual([row["hold_id"] for row in body["still_held"]],
                         [hold.hold_id])

    def test_a_failed_receipt_is_not_green(self):
        self.hold()
        self.receipt("failed")
        facts_map, unreadable = hold_eval.facts(
            self.gov, hold_eval.active(self.gov.register()))
        self.assertEqual(facts_map["at_green"], {self.AT: False})
        self.assertEqual(unreadable, [])

    def test_an_unreadable_store_keeps_the_hold_and_names_it(self):
        hold = self.hold()
        self.conn.execute("ALTER TABLE receipts RENAME TO receipts_gone")
        self.conn.commit()
        facts_map, unreadable = hold_eval.facts(
            self.gov, hold_eval.active(self.gov.register()))
        self.assertNotIn("at_green", facts_map)
        named = [one for one in unreadable if one.get("fact") == "at_green"]
        self.assertEqual(len(named), 1, unreadable)
        self.assertEqual(named[0]["at"], self.AT)
        body = hold_eval.evaluate(self.gov.register(), facts_map)
        self.assertEqual(body["released"], [])
        self.assertEqual([row["hold_id"] for row in body["still_held"]],
                         [hold.hold_id])


class Predicate(Base):
    """Row 644: no predicate, no hold — and lead work still runs."""

    def test_a_hold_without_a_predicate_is_refused_and_lead_work_runs(self):
        """Red when the hold is accepted, or lead work waits on it."""
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.hold("PROJ-1", ())
        self.assertEqual(caught.exception.code, ifc.HOLD_PREDICATE_REQUIRED)
        self.assertEqual(self.register.holds(), [])

        free, held = hold_eval.lead_work(self.register.holds(),
                                         [{"key": "PROJ-1"}, {"key": "PROJ-2"}])
        self.assertEqual([row["key"] for row in free], ["PROJ-1", "PROJ-2"])
        self.assertEqual(held, [])

    def test_a_free_expression_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.hold("PROJ-1", ("PROJ-1 is done and the owner said so",))
        self.assertEqual(caught.exception.code, ifc.PREDICATE_EXPRESSION)


class Scope(Base):
    """The shipped scope rule: a lane's hold covers its children, not a sibling."""

    def test_a_lane_hold_covers_children_and_stops_at_the_sibling(self):
        self.hold("s7a/lane-a", (ifc.HoldPredicate("time", due_at=NOW),))
        holds = hold_eval.active(self.register)
        self.assertTrue(hold_eval.gated(holds, lane="s7a/lane-a"))
        self.assertTrue(hold_eval.gated(holds, lane="s7a/lane-a/child"))
        self.assertFalse(hold_eval.gated(holds, lane="s7a/lane-b"))
        free, held = hold_eval.lead_work(holds, [
            {"key": "A-1", "lane": "s7a/lane-a"},
            {"key": "B-1", "lane": "s7a/lane-b"}])
        self.assertEqual([row["key"] for row in free], ["B-1"])
        self.assertEqual([row["key"] for row in held], ["A-1"])


class Dispatched(Base):
    """AUT-1#4: a hold gates its own scope and nothing else, in the real tick.

    The audit's cut (neon row 10): make `hold_eval.gating` answer every target
    while any hold is active, and lead-owned work outside the hold stops being
    dispatched. The cited `test_resume.py::Hold` and `test_gov_holds.py::Scope`
    stayed green under that cut -- they never enter `tick.Governor`.
    """

    def target(self, key, lane, ticket="PROJ-1"):
        body = dict(gov_kit.TARGET)
        body.update(key=key, lane=lane, tracker_ticket=ticket,
                    selection={"keys": [ticket]})
        return body

    def hold(self, governor, scope):
        return governor.register().place_hold(
            scope, "an unmet release predicate", "github:comment:1",
            (ifc.HoldPredicate("time", due_at="2030-01-01T00:00:00"),))

    def test_a_hold_on_another_ticket_does_not_stop_the_dispatch(self):
        """Non-gated lead-owned work runs while a hold stands somewhere else."""
        governor = self.governor(targets=[self.target("t-free", "s7b/a")])
        held = self.hold(governor, "PROJ-2")
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-free"], report.dispatch)
        self.assertEqual([one.hold_id
                          for one in hold_eval.active(governor.register())],
                         [held.hold_id], "the hold did not stand")

    def test_a_hold_on_the_target_s_own_ticket_gates_it(self):
        governor = self.governor(targets=[self.target("t-held", "s7b/b")])
        held = self.hold(governor, "PROJ-1")
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        ready = [one for one in report.dispatch["ready"]
                 if one["target"] == "t-held"]
        self.assertTrue(ready, report.dispatch)
        self.assertEqual(ready[0].get("gated_by"), held.hold_id, report.dispatch)


if __name__ == "__main__":
    unittest.main()
