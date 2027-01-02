#!/usr/bin/env python3
"""F-49#2: the red main's repair ticket is asked for a lane of its own (GOV-7).

GOV-7 (plan row 41: "Known blocker or red main becomes a ticketed lane
automatically"; row 610: "red main opens lane in one tick"). The shipped pass
read the newest finished run of every required check and opened one ticket per
head (`REDMAIN-<head>`) — and then decided only the **configured** targets, so
the repair ticket was a row nobody asked anything about: no lane, and no record
of why it has none.

These nodes drive the shipped `Governor.tick()` and hold the half that is built:

  * the tick that records a red main asks for the repair ticket's own lane
    (`repair/REDMAIN-<head>`), and `report.dispatch["repair"]` carries the
    answer, once, by ticket;
  * a second pass in a fresh `Governor` on the same store records the same
    answer and starts nothing twice;
  * the answer for a ticket no board offers is named and pages nobody — the
    board never held the ticket, so no gate refused the lane.

The start itself is **not built**, and these nodes say why in their own words:
`REDMAIN-<head>` is no tracker's key (`core/project_config.key_ok`: jira and
fixture keys are digits after the hyphen, bitbucket and github keys are digits),
so no board offers it and no plan can be published on it, and the start's order
refuses a run with no plan digest (`gov/lane_order.py`). That is an owner
decision, named in this lane's report.

Run: python -m unittest test_f49_repair_lane -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import test_survivors_repair_lane as repair_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402

HEAD = adapter_doubles.HEAD_SHA


class Base(GovCase):
    """A red head, and the repair ticket the tick's own reader opens for it."""

    red_head = repair_tests.Base.red_head
    tickets = repair_tests.Base.tickets
    sessions_of = repair_tests.Base.sessions_of

    def red_of(self, report):
        """The red verdict this pass recorded (the ticket's own key)."""
        for one in (report.dispatch or {}).get("red_main") or ():
            if one.get("state") == "red":
                return one
        return None

    def lane_of(self, answer):
        return dispatch.REPAIR_LANE % answer.get("ticket")

    def answers(self, report):
        """The repair stage's own record: one entry per ticket."""
        return list((report.dispatch or {}).get("repair") or ())

    def answer_for(self, report, key):
        for one in self.answers(report):
            if one.get("ticket") == key:
                return one
        return None


class Attempt(Base):
    def test_the_tick_that_sees_red_main_asks_for_the_repair_lane(self):
        governor = self.governor()
        self.red_head(governor)
        report = self.tick(governor)
        red = self.red_of(report)
        self.assertIsNotNone(red, report.dispatch.get("red_main"))
        self.assertTrue(red.get("opened"), red)
        key = red["ticket"]
        one = self.answer_for(report, key)
        self.assertIsNotNone(
            one, "the pass that opened the repair ticket asked for no lane of "
                 "its own: %r" % (self.answers(report),))
        self.assertEqual(one.get("lane"), dispatch.REPAIR_LANE % key, one)
        self.assertNotEqual(one.get("state"), "started", one)
        self.assertEqual(self.sessions_of(self.lane_of(one)), [],
                         "a repair lane started on a ticket no board offers")
        self.assertEqual(len(self.tickets(key)), 1, self.tickets(key))


class Restart(Base):
    def test_a_second_pass_asks_once_and_starts_nothing_twice(self):
        governor = self.governor()
        self.red_head(governor)
        first = self.tick(governor)
        key = self.red_of(first)["ticket"]
        governor.close()
        fresh = self.governor()
        self.red_head(fresh)
        report = self.tick(fresh)
        one = self.answer_for(report, key)
        self.assertIsNotNone(one, self.answers(report))
        self.assertEqual(one.get("lane"), dispatch.REPAIR_LANE % key, one)
        self.assertEqual(self.sessions_of(dispatch.REPAIR_LANE % key), [],
                         "the pass after a restart started a repair lane")
        self.assertEqual(len(self.tickets(key)), 1, self.tickets(key))
        self.assertEqual([row for row in report.dispatch.get("started") or ()],
                         [],
                         "the pass after a restart started work again: %r"
                         % (report.dispatch.get("started"),))


class NotOffered(Base):
    def test_a_ticket_the_board_never_offers_pages_nobody(self):
        """A ticket the tracker answers for is still the board's to offer."""
        governor = self.governor()
        self.red_head(governor)
        report = self.tick(governor)
        key = self.red_of(report)["ticket"]
        # the tracker holds the ticket (a dict lookup, no key rule); the board
        # still does not offer it: the project's selection names its own keys
        self.tracker(governor).tickets[key] = ifc.TicketView(
            key, "In Progress", 0, title="red main", body="a repair lane")
        second = self.tick(governor)
        one = self.answer_for(second, key)
        self.assertIsNotNone(one, self.answers(second))
        self.assertTrue(str(one.get("code") or "").startswith("readiness_"),
                        one)
        pages = [row for row in governor._raw_tracker.comments.get(
                     adapter_doubles.TICKET, ()) if key in str(row.body)]
        self.assertEqual(pages, [],
                         "the governor paged the owner about a ticket the board "
                         "never held: %r" % (pages,))
        self.assertEqual(self.sessions_of(dispatch.REPAIR_LANE % key), [])


if __name__ == "__main__":
    unittest.main()
