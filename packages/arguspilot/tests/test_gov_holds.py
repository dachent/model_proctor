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

NOW = "2026-12-24T10:00:00"          # the register's own spelling, UTC
LATE = "2026-12-24T10:00:00+00:00"   # the governor's zoned spelling


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.conn = self.store()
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
                                  {"now": LATE,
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
        body = hold_eval.evaluate(self.register, {"now": LATE,
                                                  "ticket_status":
                                                      {"PROJ-1": "CODING"}})
        self.assertEqual(body["released"], [])
        self.assertEqual([row["hold_id"] for row in body["still_held"]],
                         [hold.hold_id])
        free, held = hold_eval.lead_work(hold_eval.active(self.register),
                                         [{"key": "PROJ-1"}])
        self.assertEqual(free, [])
        self.assertEqual(held[0]["hold_id"], hold.hold_id)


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


if __name__ == "__main__":
    unittest.main()
