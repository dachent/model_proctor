#!/usr/bin/env python3
"""GOV-4 r2: the stop's moment is its **first** row, not its newest.

A stop takes several passes — one per tick — and each pass writes a newer stop
row. A reason's age was read against the **newest** row's ledger `seq`, so an
owner's line (or a plan) written between the first pass and the closing one was
"older than the stop" and dropped for good: the operator's stop then ate work
the owner wrote while it ran. The stop's moment is the first row of the episode;
everything written after that row is kept and goes out once the stop is closed.

Both nodes drive the real `Governor.tick()`.

Run: python -m unittest test_gov_stop_settles_r2 -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import reasons  # noqa: E402
import test_gov_stop_settles as r0  # noqa: E402

LANE = r0.LANE
SID = r0.SID


class Base(r0.Base):
    """r0's cancel fixture, plus the owner's line from r1's."""

    def owner_line(self, governor, ticket=gov_kit.adapter_doubles.TICKET,
                   ruling="r-1", directive="d-1"):
        """The owner's directive, with the ledger event it came to be in."""
        import hashlib
        import ledger as ledger_module
        import interfaces as ifc
        stamp = governor.now()
        self.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?, 'directive', "
            "'go', ?, 'src-1', 'owner', 1, ?)",
            (ruling, hashlib.sha256(b"go").hexdigest(), stamp))
        self.conn.execute(
            "INSERT INTO directives(id, ruling_id, ticket_key, text, "
            "created_at, written_back_at, written_back_comment_id) "
            "VALUES(?, ?, ?, 'go', ?, ?, 'jira:comment:1')",
            (directive, ruling, ticket, stamp, stamp))
        self.conn.commit()
        ledger_module.Ledger(conn=self.conn).append(self.conn, ifc.Event(
            event_id="directive:%s:create:1" % directive, kind="ruling",
            entity_type="directive", entity_id=directive, at=stamp,
            ticket_key=ticket, payload={"source": "jira:comment:1"}), 0)
        return "directive:%s" % directive

    def ticks_until_stop_row(self, governor, seconds=60.0):
        """Tick until the newest stop row is closed or given up; every report."""
        import time
        deadline = time.monotonic() + seconds
        reports = []
        while True:
            reports.append(self.tick(governor))
            state = str(self.stop_row().get("state") or "")
            if state in ("closed", "given_up"):
                return reports
            left = deadline - time.monotonic()
            if left <= 0:
                return reports
            time.sleep(min(2.0, left))

    def reason_state(self, reason_id):
        import json
        body = {}
        for row in self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='wake_reason' "
                "ORDER BY seq").fetchall():
            one = json.loads(row["payload"] or "{}")
            if one.get("reason_id") == reason_id:
                body = one
        return body


class BetweenPasses(Base):
    """The owner writes while the stop is still taking its passes."""

    def test_the_owner_s_line_between_the_passes_is_kept(self):
        """A cancel: the line written between pass 1 and the closing pass is sent."""
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        self.cancel(governor)
        self.tick(governor)                    # the stop's first pass
        first = self.stop_row()
        self.assertEqual(first.get("state"), "open",
                         "the fixture's first pass proved the stop already: %s"
                         % (first,))
        reason_id = self.owner_line(governor)  # while the stop is still running
        arrived = len(governor.host.fake.requests)
        self.ticks_until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(
            len(after), 1,
            "the owner's line written between the stop's passes was dropped: "
            "%s (%s)" % ([one.get("path") for one in after],
                         self.reason_state(reason_id)))
        self.assertNotEqual(self.reason_state(reason_id).get("state"),
                            reasons.DROPPED,
                            "the stop dropped the owner's line: %s"
                            % (self.reason_state(reason_id),))

    def test_the_owner_s_line_between_the_passes_of_a_given_up_stop_is_kept(self):
        """A stop that gives up: the line written while it ran is still sent."""
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.cancel(governor)
        self.tick(governor)                    # the stop's first pass
        self.assertEqual(self.stop_row().get("state"), "open",
                         "the fixture's first pass proved the stop already: %s"
                         % (self.stop_row(),))
        reason_id = self.owner_line(governor)
        arrived = len(governor.host.fake.requests)
        self.ticks_until_stop_row(governor)
        self.assertEqual(self.stop_row().get("state"), "given_up",
                         "the stop did not give up: %s" % (self.stop_row(),))
        # the host gets to the cancel after all: the turn the stop found ends
        governor.host.fake.finish(sid, "interrupted")
        self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(
            len(after), 1,
            "the owner's line written while the stop ran was dropped by the "
            "given-up stop: %s (%s)"
            % ([one.get("path") for one in after],
               self.reason_state(reason_id)))
        self.assertNotEqual(self.reason_state(reason_id).get("state"),
                            reasons.DROPPED,
                            "the given-up stop dropped the owner's line: %s"
                            % (self.reason_state(reason_id),))


if __name__ == "__main__":
    unittest.main()
