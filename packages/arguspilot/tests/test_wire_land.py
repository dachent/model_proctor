#!/usr/bin/env python3
"""WIRE-A package 9 — the owner's land condition, judged before the Done ask.

CLO-1/CLO-2 (5.1 rows 2, 5): completeness is decided where the Done ask is made.
The facts are the machine's only (the ledger's tickets, the read the ask path
already made, the register's rulings); an unmet condition sends no ask and the
reason names it. The owner's typed ruling in the register is the one other way.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_land.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import wiring  # noqa: E402

TICKET = adapter_doubles.TICKET


class Land(GovCase):
    def test_no_condition_sends_the_ask(self):
        governor = self.governor()
        answer = wiring.closure_complete(governor, TICKET)
        self.assertTrue(answer["land"], answer)
        self.assertIsNone(answer["condition"], answer)

    def test_a_condition_the_machine_cannot_show_is_unmet_and_no_ask_is_sent(self):
        governor = self.governor()
        register = governor.register()
        hold = ifc.Hold(hold_id="h-land", scope=TICKET, reason="the owner lands it",
                        source_id="github:comment:1", state="held",
                        predicates=("pr_merged:example/assignment#7",))
        if not hasattr(register, "place_hold"):
            self.skipTest("this register cannot place a hold")
        register.place_hold(TICKET, "the owner lands it", "github:comment:1",
                            predicates=[ifc.HoldPredicate(
                                "pr_merged", repo="example/assignment",
                                pr_number=7)])
        with self.assertRaises(Exception) as caught:
            wiring.closure_complete(governor, TICKET,
                                    pr={"repo": "example/assignment",
                                        "number": 7, "merged": False})
        self.assertEqual(getattr(caught.exception, "code", None),
                         "land_condition_unmet", caught.exception)
        self.assertIn("pr_merged", str(caught.exception))

    def test_the_owner_ruled_fact_satisfies_it(self):
        governor = self.governor()
        register = governor.register()
        if not hasattr(register, "place_hold"):
            self.skipTest("this register cannot place a hold")
        register.place_hold(TICKET, "the owner lands it", "github:comment:1",
                            predicates=[ifc.HoldPredicate(
                                "pr_merged", repo="example/assignment",
                                pr_number=7)])
        answer = wiring.closure_complete(governor, TICKET,
                                         pr={"repo": "example/assignment",
                                             "number": 7, "merged": True})
        self.assertTrue(answer["land"], answer)


if __name__ == "__main__":
    unittest.main()
