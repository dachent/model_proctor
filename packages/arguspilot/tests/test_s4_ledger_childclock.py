#!/usr/bin/env python3
"""LED-6 R20 (G-6 note): a child's prompt is stamped with the tick's own clock.

The governor's tick carries one time; every prompt it records — a lane's start
and wake, a child's order, the word to its parent — is stamped with it, never
with the wall clock behind its back. A child whose order is stamped later than
the message it sent is counted unattributed.

This node runs the real `Governor.tick()` on a governor whose clock stands an
hour behind the wall: one lane starts, a child is opened and told its order, and
the child's session is closed from a marker.
"""
import datetime
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET
LANE = "s7a/lane-a"
ORDER = "Do the one subtask: read the fixture and answer with its key.\n"


def world(case):
    class Harness(GovCase):
        def runTest(self):
            pass

    made = Harness()
    made.setUp()
    case.addCleanup(made._tidy)
    return made


def behind():
    base = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

    def one(seconds):
        return datetime.datetime.fromtimestamp(
            base - 3600 + seconds,
            datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return [one(0), one(120), one(240)]


def stepped(governor, fixed):
    real = governor.now

    def now(at=None):
        return real(at) if at is not None else fixed["t"]

    governor.now = now


def ms_of(stamp):
    import host_log
    return int(host_log.parse_time(stamp).timestamp()) * 1000


class AChildsPromptTakesTheTicksClock(unittest.TestCase):
    """The order's own record carries the tick's time, so its message counts."""

    def test_the_childs_order_is_stamped_with_the_ticks_clock(self):
        import state_schema
        case = world(self)
        governor = case.governor(project=kit.project())
        kit.seed_owner_plan(case, governor)
        t1, t2, t3 = behind()
        fixed = {"t": t1}
        stepped(governor, fixed)
        started = [one for one in case.tick(governor).dispatch.get("started")
                   or () if one.get("lane") == LANE][0]
        parent = started["session_id"]
        import state_service
        request = ifc.StateRequest(
            request_id="r-child-1", sid=parent, verb="child",
            register_revision=0, ticket_key=TICKET,
            payload={"parent": parent, "purpose": "one subtask",
                     "order": ORDER},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        fixed["t"] = t2
        opened = [one for one in case.tick(governor).spool.get("children") or ()
                  if one.get("state") == "opened"][0]
        child_sid = opened["child_sid"]
        order_id = "child-order-%s" % child_sid
        rows = []
        for row in case.conn.execute(
                "SELECT payload FROM events WHERE entity_type='prompt' "
                "ORDER BY seq"):
            body = json.loads(row["payload"] or "{}")
            if body.get("prompt_id") == order_id:
                rows.append(body)
        self.assertTrue(rows, "the child's order was not recorded")
        self.assertEqual({one.get("at") for one in rows}, {t2}, rows)
        folder = case.roots.tmp / child_sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": ms_of(t2) + 1000,
             "message": {"role": "user", "id": order_id,
                         "content": ORDER}}) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % child_sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": child_sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        fixed["t"] = t3
        case.tick(governor)
        self.assertFalse(marker.exists(), "the child was not closed")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (child_sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)


if __name__ == "__main__":
    unittest.main()
