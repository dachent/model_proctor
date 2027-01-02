#!/usr/bin/env python3
"""GOV-4#2: the shipped cancel carries the session's background work.

GOV-4 (plan row 59, R20): for a lane in a host session, stop is the host's cancel
for "that session, its agent and its background work", followed by a read-back of
activity idle and no queued prompt. SES-1 and S3 (the owner's ruling of
2026-12-21) make that explicit in the call: `POST /api/v1/sessions/{id}:cancel`
with `include_background: true`.

The reader's cut — `packages/arguspilot/session_host.py`: `{"include_background":
True}` -> `False` — kept every named node green, because none of them gave a
session background work the host would keep without it. This node does: the fake
host honours the flag the way the host does (with it the session's background
work ends, without it the session's own activity stays `background`), and the
stop is driven through the shipped tick. Turning the flag off leaves the lane
working, so the stop cannot close quietly.

Run: python -m unittest test_survivors_background -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_survivors_tree as tree_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

LANE = tree_tests.LANE
PARENT = "session_lane"
SID = "session_helper"


class Base(GovCase):
    """The tree file's own steps, bound by name (no base outside this file)."""

    add = tree_tests.Base.add
    lease = tree_tests.Base.lease
    until_closed = tree_tests.Base.until_closed
    cancel = tree_tests.Base.cancel
    answer = tree_tests.Base.answer
    stop_row = tree_tests.Base.stop_row
    stop_rows = tree_tests.Base.stop_rows

    def lane_with_background(self, governor, *, turn=False, queued=False,
                             sid=SID):
        """The lane's session, and a child session under it doing the work.

        The work is the child's on purpose: a turn of the lane's **own** session
        is answered by the governor's own wake (`gov/turns.py`: "the turn ended;
        the governor tells it to go on"), which would put the lane back to work
        whatever the cancel did, and this node is about the cancel's own reach.
        `activity: background` is the host's own word for work that is not a
        turn (`gov/stop.py`'s enumerated `ACTIVITY_WORDS`); the fixture's host
        models S3's finding that a cancel without `include_background` leaves it
        running.
        """
        parent = self.add(governor, PARENT, ">> " + LANE,
                          lease=self.lease(governor, PARENT).lease_id)
        lease = self.lease(governor, sid)
        governor.host.fake.add(sid, ">> >> " + LANE,
                               metadata={"bvh_lane": LANE},
                               activity="background", background=True)
        self.conn.execute(
            "INSERT INTO sessions(sid, parent_sid, name, state, lane, lease_id) "
            "VALUES(?, ?, ?, 'active', ?, ?)",
            (sid, parent, ">> >> " + LANE, LANE, lease.lease_id))
        self.conn.commit()
        governor.host.fake.drop_queue_on_cancel = False
        if turn:
            governor.host.prompt(sid, "the work of the lane", "p-1")
        if queued:
            governor.host.prompt(sid, "the queued one", "p-2")
        return sid


class Background(Base):
    def test_the_cancel_takes_the_session_s_background_work(self):
        governor = self.governor()
        sid = self.lane_with_background(governor)
        fake = governor.host.fake
        self.assertTrue(fake.sessions[sid].get("background"),
                        "the fixture's session has no background work")
        request = self.cancel(governor)
        self.until_closed(governor, seconds=60.0)
        final = self.stop_row(governor)
        self.assertEqual(final.get("state"), "closed",
                         "the background work of the lane outlived the cancel: %r"
                         % (final,))
        self.assertTrue((final.get("proven") or {}).get("quiet"), final)
        self.assertFalse(fake.sessions[sid].get("background"),
                         "the host still runs the session's background work")
        self.assertEqual(fake.sessions[sid].get("activity"), "idle",
                         fake.sessions[sid].get("activity"))
        self.assertEqual(((final.get("readback") or {}).get(sid) or {}
                          ).get("activity"), "idle", final.get("readback"))
        self.assertTrue(self.answer(governor, request).ok)

    def test_a_turn_a_helper_and_a_queued_prompt_all_end(self):
        """S3's three observed survivors: the blocked turn, the helper, the queue."""
        governor = self.governor()
        sid = self.lane_with_background(governor, turn=True, queued=True)
        fake = governor.host.fake
        self.assertIsNotNone(fake.sessions[sid].get("turn"),
                             "the fixture's turn never started")
        self.assertTrue(fake.sessions[sid].get("queued"),
                        "the fixture's queue is empty")
        self.cancel(governor)
        self.until_closed(governor, seconds=60.0)
        final = self.stop_row(governor)
        self.assertEqual(final.get("state"), "closed",
                         "a turn, a helper or a queued prompt of the lane "
                         "outlived the stop: %r" % (final,))
        self.assertIsNone(fake.sessions[sid].get("turn"), "the turn still runs")
        self.assertIsNone(fake.sessions[sid].get("active"),
                          "the session still has an active prompt")
        self.assertEqual(list(fake.sessions[sid].get("queued") or ()), [],
                         "the queue outlived the stop")
        self.assertFalse(fake.sessions[sid].get("background"),
                         "the background work outlived the stop")
        self.assertEqual(fake.sessions[sid].get("activity"), "idle",
                         fake.sessions[sid].get("activity"))
        self.assertEqual(((final.get("readback") or {}).get(sid) or {}
                          ).get("queued"), [], final.get("readback"))


if __name__ == "__main__":
    unittest.main()
