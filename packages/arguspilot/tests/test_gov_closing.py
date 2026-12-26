#!/usr/bin/env python3
"""gov/closing.py: one step per tick toward Done (CLO-1).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_closing.py" -v
"""
import sys
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import closure_record  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = adapter_doubles.TICKET
BRANCH = "step/s7a/lane-a"
BODY = "## Acceptance\n- A1: the first item\n- A2: the second item\n"


def _stand_in():
    """J-a's stage, until `origin/step/CHECKS` carries it (marked)."""
    module = types.ModuleType("item_receipts")

    def items_for(governor, ticket):
        body = governor.tracker.read_ticket(ticket).body
        parsed = closure_record.parse_acceptance(body)
        items = parsed.get("items") or ()
        return {"items": [{"item": "A%d" % number, "problem": None,
                           "receipt": "R-%d" % number}
                          for number, _text in enumerate(items, 1)]}, None

    module.items_for = items_for
    return module


class Base(GovCase):
    def landed(self, **over):
        """A merged PR for the ticket's branch, through the code host's writers."""
        governor = self.governor(**over)
        host = governor._raw_code_host
        host.create_branch(BRANCH, adapter_doubles.HEAD_SHA, "bvh:1")
        host.open_pr(BRANCH, adapter_doubles.BASE_REF, "the lane", "b", "bvh:2")
        host.merge(1, adapter_doubles.HEAD_SHA, adapter_doubles.BASE_SHA,
                   "the lane", "bvh:3")
        self.conn.execute("UPDATE tickets SET branch=? WHERE key=?",
                          (BRANCH, TICKET))
        self.conn.commit()
        return governor

    def row(self, report):
        rows = [one for one in (report.closing or {}).get("tickets", ())
                if one.get("ticket") == TICKET]
        self.assertTrue(rows, report.closing)
        return rows[0]

    def rule(self, governor, text="A1: the first item"):
        import definitional
        writer = definitional.Definitional(governor.register())
        writer.record_definitional(ifc.DefinitionalRuling(
            ruling_id="RU-1", question="which rule governs this ticket?",
            owner_verbatim=text, candidates=("a", "b"),
            measurement_script="m.py",
            measurement_script_sha256="0" * 64,
            measurement_script_commit="c" * 40))
        return "RU-1"


class ReceiptsAbsent(Base):
    def test_a_landed_ticket_without_the_stage_is_named(self):
        report = self.tick(self.landed())
        row = self.row(report)
        self.assertEqual(row["state"], "receipts_absent", row)
        self.assertIn("J-a", row["owed_by"])


class RuleWaiting(Base):
    """With J-a's stage stood in, the next missing thing is the owner's ruling."""

    def setUp(self):
        super().setUp()
        sys.modules["item_receipts"] = _stand_in()
        self.addCleanup(sys.modules.pop, "item_receipts", None)

    def test_a_ticket_with_no_owner_ruling_waits_for_the_owner(self):
        governor = self.landed()
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "CODING", 0, title="the ticket", body=BODY)
        report = self.tick(governor)
        row = self.row(report)
        self.assertEqual(row["state"], "rule_waiting", row)
        self.assertIn("owner", row["owed_by"])


class VerdictWaiting(Base):
    """The owner's words are there; the sprint has no usable verdict."""

    def setUp(self):
        super().setUp()
        sys.modules["item_receipts"] = _stand_in()
        self.addCleanup(sys.modules.pop, "item_receipts", None)

    def test_a_ticket_without_its_sprints_verdict_waits(self):
        governor = self.landed()
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "CODING", 0, title="the ticket", body=BODY)
        self.rule(governor)
        report = self.tick(governor)
        row = self.row(report)
        self.assertEqual(row["state"], "verdict_waiting", row)
        self.assertIn(row["owed_by"], ("the sprint", "sprint_ab.store"))


if __name__ == "__main__":
    unittest.main()
