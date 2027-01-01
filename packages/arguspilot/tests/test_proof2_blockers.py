#!/usr/bin/env python3
"""TRK-1 "403/404 = blocked not ready" through the real governor tick.

The reviewer's row (lanes/s1/recut-rc-2.md, TRK-1#2) said the pinned blockers
fixture put two blockers on one dependent, so the second held it whatever the
first was called. Here each dependent waits on **one** unreadable blocker — a
read the tracker forbids (403) and a ticket it does not have (404) — and the
governor's own tick must start nothing, name the blocker, and name the two
answers apart. The board's refusal (403 on the list) has its pinned tick node.

Run: python -m unittest test_proof2_blockers -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET


class Answers(GovCase):
    """One dependent, one blocker, and the tracker's own answer for it."""

    def dependent(self, governor, blocker):
        tracker = governor._raw_tracker
        original = tracker.read_ticket
        answer = {"PROJ-403": ifc.InterfaceRefused(
                      "TrackerAdapter", "read_ticket", ifc.ADAPTER_REFUSED,
                      "403 Forbidden"),
                  "PROJ-404": None}[blocker]

        def read_ticket(key, _answer=answer, _blocker=blocker):
            if key == _blocker:
                if isinstance(_answer, BaseException):
                    raise _answer
                return _answer
            return original(key)

        tracker.read_ticket = read_ticket
        tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "In Progress", 0, dependencies=(blocker,))

    def answer_of(self, governor):
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        self.assertEqual(self.host(governor).sessions, {},
                         "a lane started behind an unreadable blocker")
        (one,) = [row for row in body["no_start"] if row["target"] == "t-1"]
        return body, one

    def test_a_forbidden_blocker_blocks_its_only_dependent(self):
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        self.dependent(governor, "PROJ-403")
        body, one = self.answer_of(governor)
        self.assertEqual(one["code"], "readiness_blocker_unknown", one)
        self.assertEqual(one["readiness"]["blocker"], "PROJ-403", one)
        rows = {row["key"]: row for row in body["readiness"]["blocked"]}
        self.assertEqual(rows["PROJ-403"]["reason"], "read_fault",
                         rows["PROJ-403"])

    def test_a_missing_blocker_blocks_its_only_dependent(self):
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        self.dependent(governor, "PROJ-404")
        body, one = self.answer_of(governor)
        self.assertEqual(one["code"], "readiness_blocker_unknown", one)
        self.assertEqual(one["readiness"]["blocker"], "PROJ-404", one)
        rows = {row["key"]: row for row in body["readiness"]["blocked"]}
        self.assertEqual(rows["PROJ-404"]["reason"], "unreadable",
                         rows["PROJ-404"])
        self.assertIn("no such ticket", str(rows["PROJ-404"].get("cause")))
        self.assertNotEqual(rows["PROJ-404"]["reason"], "read_fault",
                            "a 404 and a 403 are named apart")


if __name__ == "__main__":
    unittest.main()
