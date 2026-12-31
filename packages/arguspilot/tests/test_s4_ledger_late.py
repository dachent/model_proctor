#!/usr/bin/env python3
"""LED-6 R8/R20 (G-5): a later capture may correct unattributed to governor.

A capture run mid-session stores the governor's own start prompt as another
holder's message: the close has not copied the record into the trace yet. At the
close the governor's record proves the message, so the later capture moves the
row to `governor` — and only towards governor when the record proves it, never on
the store's own word.

This node runs the real `Governor.tick()` for the close and the shipped
`core/owner_input.capture` for the middle: one lane starts, its log carries the
order under the prompt's id, the middle capture stores it, the close counts it.
"""
import json
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from gov_kit import GovCase  # noqa: E402


def world(case):
    class Harness(GovCase):
        def runTest(self):
            pass

    made = Harness()
    made.setUp()
    case.addCleanup(made._tidy)
    return made


def first_note(case, lane):
    return json.loads(case.conn.execute(
        "SELECT payload FROM events WHERE entity_type='prompt' AND "
        "entity_id=? ORDER BY seq LIMIT 1", (lane,)).fetchone()["payload"])


class ALaterCaptureCorrection(unittest.TestCase):
    """The middle's unattributed row is the close's governor prompt."""

    def test_the_close_corrects_a_mid_session_unattributed_row(self):
        import owner_input
        import state_schema
        case = world(self)
        governor = case.governor()
        started = (case.tick(governor).dispatch.get("started") or [])[0]
        sid, lane = started["session_id"], started["lane"]
        note = first_note(case, lane)
        prompt_id = note["prompt_id"]
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}}) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        conn = state_schema.open_trace(trace, create=True)
        try:
            mid = owner_input.capture(conn, sid, log, final=False)
        finally:
            conn.close()
        self.assertEqual(mid["unattributed"], 1, mid)
        self.assertEqual(mid["governor"], 0, mid)
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        case.tick(governor)
        self.assertFalse(marker.exists(), "the session was not closed")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)
        check = state_schema.open_trace(trace)
        try:
            row = check.execute("SELECT attribution FROM owner_messages WHERE "
                                "message_id=?", (prompt_id,)).fetchone()
        finally:
            check.close()
        self.assertIsNotNone(row, "the message is not stored")
        self.assertEqual(row["attribution"], "governor", dict(row))


if __name__ == "__main__":
    unittest.main()
