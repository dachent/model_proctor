#!/usr/bin/env python3
"""gov/closing.py: one step per tick toward Done (CLO-1)."""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_item_receipts as kit  # noqa: E402

import definitional  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import owner_rule  # noqa: E402

TICKET = kit.TICKET


class ClosingBase(kit.Base):
    def row(self, report):
        rows = [one for one in (report.closing or {}).get("tickets", ())
                if one.get("ticket") == TICKET]
        self.assertTrue(rows, report.closing)
        return rows[0]

    def definitional(self, governor, ruling_id, words, question="the rule"):
        definitional.Definitional(governor.register()).record_definitional(
            ifc.DefinitionalRuling(
                ruling_id=ruling_id, question=question, owner_verbatim=words,
                candidates=("a", "b"), measurement_script="m.py",
                measurement_script_sha256="0" * 64,
                measurement_script_commit="c" * 40))


class Waiting(ClosingBase):
    def test_items_proven_and_no_rule_wait_for_the_verdict(self):
        one, numbers = kit.platform()
        self.ticket(number=numbers["step/" + kit.LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(report.refused, {}, report.refused)
        self.assertEqual(self.row(report)["state"], "verdict_waiting",
                         report.closing)

    def test_an_item_without_its_proof_waits_for_the_receipts(self):
        one, numbers = kit.platform()
        self.ticket(text=kit.body(["1: " + kit.NODE_ONE]),
                    number=numbers["step/" + kit.LANE])
        governor = self.governor(one)
        report = governor.run_tick()
        self.assertEqual(self.row(report)["state"], "receipts_waiting",
                         report.closing)


class Rules(ClosingBase):
    def test_two_owner_rulings_are_ambiguous(self):
        one, numbers = kit.platform()
        self.ticket(number=numbers["step/" + kit.LANE])
        governor = self.governor(one)
        self.definitional(governor, "RU-1", kit.ITEM_ONE)
        self.definitional(governor, "RU-2", kit.ITEM_TWO)
        report = governor.run_tick()
        self.assertEqual(self.row(report)["state"], "ambiguous", report.closing)

    def test_no_ruling_is_the_readers_none(self):
        one, numbers = kit.platform()
        self.ticket(number=numbers["step/" + kit.LANE])
        governor = self.governor(one)
        answer = owner_rule.for_ticket(governor, TICKET,
                                       [kit.ITEM_ONE, kit.ITEM_TWO])
        self.assertEqual(answer["state"], "none")
        self.assertIs(answer["proof"], owner_rule.NONE)

    def test_a_ruling_naming_the_key_fits(self):
        one, numbers = kit.platform()
        self.ticket(number=numbers["step/" + kit.LANE])
        governor = self.governor(one)
        self.definitional(governor, "RU-1", "the owner's words",
                          question="the rule for " + TICKET)
        answer = owner_rule.for_ticket(governor, TICKET,
                                       [kit.ITEM_ONE, kit.ITEM_TWO])
        self.assertEqual(answer["state"], "found")
        self.assertEqual(answer["ruling_id"], "RU-1")


if __name__ == "__main__":
    unittest.main()
