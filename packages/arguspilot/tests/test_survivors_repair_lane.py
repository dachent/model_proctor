#!/usr/bin/env python3
"""GOV-7#1: red main opens a lane in one tick.

GOV-7 (plan row 41): "Known blocker or red main becomes a ticketed lane
automatically"; row 610: "red main opens lane in one tick". The shipped pass
reads the newest finished run of every required check (`dispatch.red_main`), and
on a failure it opens one ticket per head (`REDMAIN-<head>`) — and the same
pass then decides the target's lane, which starts at the head that went red.

The reader's cut — `gov/dispatch.py`: `return _start_new(...)` ->
`return {"target": target.key, "state": "no_start"}` ("lane starts switched
off") — left all four named `RedMain` nodes green: they read the ticket, and none
of them says a lane was started. This node drives one real `Governor.tick()` and
asks for both facts in that one pass, then for the pass that dies between them
and the next one: nothing twice, nothing withdrawn. A code host whose head
cannot be read is named, and opens no ticket.

Run: python -m unittest test_survivors_repair_lane -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402

TARGET = "t-1"
LANE = "s7a/lane-a"


class Base(GovCase):
    def red_head(self, governor, *, jobs=("suites",), required=("suites",)):
        """The code host: one required check, its newest finished run failed."""
        host = governor._raw_code_host
        head = host.read_head(adapter_doubles.BASE_REF)
        host.runs = {"r-red": ifc.RunView("r-red", head, "failure",
                                          jobs=tuple(jobs))}
        host.required_checks = lambda ref: list(required)
        return head

    def tickets(self, key):
        return [dict(one) for one in self.conn.execute(
            "SELECT key, state FROM tickets WHERE key=?", (key,)).fetchall()]

    def red_events(self, key):
        return [dict(one) for one in self.conn.execute(
            "SELECT id, entity_type, entity_id FROM events WHERE entity_id=? "
            "AND entity_type='red_main'", (key,)).fetchall()]

    def sessions_of(self, lane):
        return [dict(one) for one in self.conn.execute(
            "SELECT sid, lane, state FROM sessions WHERE lane=?",
            (lane,)).fetchall()]


class OnePass(Base):
    def test_one_pass_opens_the_ticket_and_starts_the_lane(self):
        governor = self.governor()
        head = self.red_head(governor)
        report = self.tick(governor)
        reds = report.dispatch.get("red_main") or []
        self.assertEqual(len(reds), 1, reds)
        red = reds[0]
        self.assertEqual(red.get("state"), "red", red)
        self.assertEqual(red.get("failed"), ["suites"], red)
        self.assertTrue(red.get("opened"),
                        "the pass read the head red and opened no repair ticket: "
                        "%r" % (red,))
        key = red.get("ticket")
        self.assertEqual(len(self.tickets(key)), 1,
                         "the repair ticket is not one row of the store: %r"
                         % (self.tickets(key),))
        self.assertEqual([one["entity_id"] for one in self.red_events(key)],
                         [key], "the red-main decision is not one event")
        # the same pass started the lane, at the head that went red
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("state") == "started"]
        self.assertEqual([one.get("target") for one in started], [TARGET],
                         "the pass that opened the repair ticket started no "
                         "lane: %r" % (report.dispatch.get("no_start"),))
        start = started[0]
        self.assertEqual(start.get("lane"), LANE, start)
        self.assertTrue((start.get("run") or {}).get("bound"), start)
        sid = start.get("session_id")
        self.assertTrue(sid, start)
        rows = self.sessions_of(LANE)
        self.assertEqual([(one["sid"], one["state"]) for one in rows],
                         [(sid, "active")],
                         "the started lane has no session of its own: %r"
                         % (rows,))
        self.assertEqual((start.get("workspace") or {}).get("base_sha"), head,
                         "the lane did not start at the head that went red: %r"
                         % (start.get("workspace"),))


class Crash(Base):
    def test_a_pass_that_dies_before_the_start_leaves_nothing_twice(self):
        """The ticket is written, the start dies; the next pass starts once."""
        governor = self.governor()
        self.red_head(governor)
        real = dispatch._start_new

        def dies(governor, target, stamp, **kwargs):
            raise RuntimeError("the pass died between the ticket and the start")

        dispatch._start_new = dies
        try:
            with self.assertRaises(Exception) as caught:
                self.tick(governor)
        finally:
            dispatch._start_new = real
        self.assertIn("died between", str(getattr(caught.exception, "detail", "")
                                          or caught.exception))
        reds = [dict(one) for one in self.conn.execute(
            "SELECT key FROM tickets WHERE key LIKE 'REDMAIN-%'").fetchall()]
        self.assertEqual(len(reds), 1,
                         "the pass that died left no repair ticket behind: %r"
                         % (reds,))
        key = reds[0]["key"]
        self.assertEqual(self.sessions_of(LANE), [],
                         "the pass that died started a lane anyway")
        # the next pass: the ticket stands, nothing is opened twice, and the
        # lane starts once
        report = self.tick(governor)
        red = (report.dispatch.get("red_main") or [{}])[0]
        self.assertEqual(red.get("state"), "red", red)
        self.assertEqual(red.get("ticket"), key, red)
        self.assertFalse(red.get("opened"),
                         "the second pass opened the repair ticket a second "
                         "time: %r" % (red,))
        self.assertEqual(len(self.tickets(key)), 1, self.tickets(key))
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("state") == "started"]
        self.assertEqual([one.get("target") for one in started], [TARGET],
                         "the second pass did not start the lane the first pass "
                         "left: %r" % (report.dispatch.get("no_start"),))
        self.assertEqual(len(self.sessions_of(LANE)), 1,
                         "the lane has more than its one session: %r"
                         % (self.sessions_of(LANE),))


class Unreadable(Base):
    def test_a_head_that_cannot_be_read_is_named_and_opens_no_ticket(self):
        governor = self.governor()
        host = governor._raw_code_host

        def read_head(ref):
            raise ifc.InterfaceRefused("CodeHost", "read_head", ifc.ADAPTER_UNKNOWN,
                                       "the code host cannot answer for %s" % ref)

        host.read_head = read_head
        report = self.tick(governor)
        red = (report.dispatch.get("red_main") or [{}])[0]
        self.assertEqual(red.get("state"), "unknown", red)
        self.assertIn(ifc.ADAPTER_UNKNOWN, str(red.get("why")),
                      "the unreadable head is not named with its code: %r"
                      % (red,))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE key LIKE 'REDMAIN-%'").fetchone()[0],
            0, "a ticket was opened for a head nobody could read")


if __name__ == "__main__":
    unittest.main()
