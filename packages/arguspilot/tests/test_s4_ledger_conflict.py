#!/usr/bin/env python3
"""LED-6 R20/R24 (G-3): a contradicting trace row is corrected, never a block.

The session can write its own `trace.db`, so it can plant a `governor_prompts`
row that contradicts the governor's record for the same prompt id. The close
must not be held by it: the row is an output, overwritten from the record (the
text hash and kind the governor wrote before the send), named in the close's own
body, and the count is the record's.

This node runs the real `Governor.tick()`: one lane starts, its trace holds the
start's prompt id with another text, and the host's log holds the governor's
own message under that id.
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


class AContradictingRowIsCorrected(unittest.TestCase):
    """A planted row for the governor's own prompt id never blocks the close."""

    def test_a_conflicting_trace_row_is_overwritten_and_named(self):
        import owner_input
        import state_schema
        case = world(self)
        governor = case.governor()
        started = (case.tick(governor).dispatch.get("started") or [])[0]
        sid, lane = started["session_id"], started["lane"]
        note = first_note(case, lane)
        prompt_id = note["prompt_id"]
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        trace = folder / "trace.db"
        conn = state_schema.open_trace(trace, create=True)
        try:
            conn.execute(
                "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                "text_hash, kind) VALUES(?, ?, ?, ?, ?)",
                (prompt_id, sid, time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime()),
                 owner_input.text_hash("a text the governor never sent"),
                 "prompt"))
            conn.commit()
        finally:
            conn.close()
        later = int(time.time() * 1000) + 60000
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}}) + "\n", encoding="utf-8")
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        report = case.tick(governor)
        closed = [one for one in report.sessions or ()
                  if one.get("sid") == sid]
        self.assertTrue(closed, report.sessions)
        self.assertEqual(closed[0].get("state"), "closed", closed[0])
        self.assertFalse(marker.exists(), "the close was not finished")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)
        self.assertEqual((closed[0].get("prompts") or {}).get("overwritten"),
                         [prompt_id], closed[0].get("prompts"))
        check = state_schema.open_trace(trace)
        try:
            row = check.execute(
                "SELECT text_hash FROM governor_prompts WHERE prompt_id=?",
                (prompt_id,)).fetchone()
        finally:
            check.close()
        self.assertIsNotNone(row, "the governor's row is missing")
        self.assertEqual(row["text_hash"], owner_input.text_hash(sent_text),
                         "the trace kept the session's own text")


if __name__ == "__main__":
    unittest.main()
