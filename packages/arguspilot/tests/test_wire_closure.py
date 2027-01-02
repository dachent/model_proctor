#!/usr/bin/env python3
"""WIRE-A package 8 — CLO-4's Done drift, read in the governor's own tick.

The board is rendered from `control.db` and the tracker is the other side of the
same fact; one tick reads both and reports a ticket in a done word the ledger did
not record (`done_not_recorded`), a ledger DONE the tracker moved away from
(`done_outside_harness`), and a ledger DONE the tracker reopened
(`closed_not_on_tracker`). The done words are the project's own.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_closure.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = adapter_doubles.TICKET


class DoneDrift(GovCase):
    def test_a_ticket_done_on_the_tracker_and_not_in_the_ledger_is_reported(self):
        governor = self.governor()
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "DONE", 0, title="done there", body="")
        report = self.tick(governor)
        body = report.closure_drift
        self.assertFalse(body.get("ok"), body)
        kinds = [one["kind"] for one in body["rows"]]
        self.assertIn("done_not_recorded", kinds, body["rows"])
        self.assertIn("DONE", body["done"], "the project's own done word")
        rows = gov_kit.events(self.conn, "closure_drift")
        self.assertEqual(len(rows), 1, "one read, one report")
        self.assertEqual(json.loads(rows[0]["payload"])["flags"],
                         body["flags"])

    def test_a_tracker_closed_word_beside_a_ledger_done_is_done_outside(self):
        # the project's done category has two words; the harness's own is DONE,
        # and a tracker at the other one moved without the harness.
        project = json.loads(json.dumps(gov_kit.PROJECT))
        project["tracker"]["statuses"]["done"] = ["DONE", "Closed"]
        governor = self.governor(project=project)
        self.conn.execute("UPDATE tickets SET state='DONE' WHERE key=?",
                          (TICKET,))
        self.conn.commit()
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "Closed", 0, title="closed there", body="")
        report = self.tick(governor)
        body = report.closure_drift
        rows = [one for one in body["rows"]
                if one["kind"] == "done_outside_harness"]
        self.assertTrue(rows, body["rows"])
        self.assertIn("Closed", rows[0]["detail"])

    def test_a_ledger_done_the_tracker_reopened_is_reported(self):
        governor = self.governor()
        self.conn.execute("UPDATE tickets SET state='DONE' WHERE key=?",
                          (TICKET,))
        self.conn.commit()
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "CODING", 0, title="reopened there", body="")
        report = self.tick(governor)
        kinds = [one["kind"] for one in report.closure_drift["rows"]]
        self.assertIn("closed_not_on_tracker", kinds, report.closure_drift)

    def test_a_ticket_the_tracker_does_not_hold_is_named_not_fine(self):
        governor = self.governor()
        governor._raw_tracker.tickets.pop(TICKET)
        report = self.tick(governor)
        rows = report.closure_drift["rows"]
        named = [one for one in rows if one["kind"] == "unreadable"]
        self.assertTrue(named, rows)
        self.assertIn(named[0]["ticket"], report.closure_drift["counts"]
                      and [one["ticket"] for one in rows])
        self.assertEqual(report.closure_drift["counts"]["failed"], len(
            [one for one in rows if one["kind"] == "unreadable"]),
            "CTL-2: found, read and failed are counted")


if __name__ == "__main__":
    unittest.main()


class OneBoardOneFact(GovCase):
    """A488: the answer is appended when it differs, not once a tick."""

    def test_the_same_board_is_one_event_and_a_new_flag_pages_once(self):
        governor = self.governor()
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "DONE", 0, title="done there", body="")
        first = self.tick(governor)
        self.assertEqual(first.closure_drift["state"], "changed")
        self.assertIn("done_not_recorded", first.closure_drift["new_flags"])
        pages = [one for one in first.pages
                 if str(one.get("code") or "").startswith("closure_drift_")]
        self.assertEqual(len(pages), len(first.closure_drift["new_flags"]),
                         "one page per new flag")
        second = self.tick(governor)
        self.assertEqual(second.closure_drift["state"], "unchanged",
                         second.closure_drift)
        self.assertEqual(second.closure_drift["new_flags"], [])
        self.assertEqual(len(gov_kit.events(self.conn, "closure_drift")), 1,
                         "one board is one fact")
        self.assertEqual([one for one in second.pages
                          if str(one.get("code") or "")
                          .startswith("closure_drift_")], [],
                         "no second page for the same condition")
