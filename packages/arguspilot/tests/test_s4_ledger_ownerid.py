#!/usr/bin/env python3
"""LED-6 R9 (T-3): a row in the agent's trace.db never blocks the close.

The close builds the session's rows fresh from the copy of the host log and the
governor's record; a row that is already in `owner_messages` — under this session
or another — is thrown away and named, never compared and never an obstacle. A
pre-seeded row for a message the host log carries is rebuilt from the log.

This node runs the real `Governor.tick()`: one lane starts, its trace already
holds the start's message id under another session, and the session is ended.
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


class ARowOfAnotherSessionIsRebuilt(unittest.TestCase):
    """The agent's store cannot hold the close."""

    def test_a_row_of_another_session_is_thrown_away_and_the_close_runs(self):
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
            conn.execute(
                "INSERT INTO owner_messages(message_id, session_id, at, "
                "turn_position, text_hash, prompt_id, attribution, lane, "
                "source, unread_reason) VALUES(?, ?, ?, NULL, ?, NULL, "
                "'unattributed', NULL, 'host_log', NULL)",
                (prompt_id, "other-session-999",
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 owner_input.text_hash(sent_text)))
            conn.commit()
        finally:
            conn.close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        report = case.tick(governor)
        closed = [one for one in report.sessions or ()
                  if one.get("sid") == sid]
        self.assertTrue(closed, report.sessions)
        self.assertEqual(closed[0].get("state"), "closed", closed[0])
        self.assertFalse(marker.exists(), "the row blocked the close")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)
        self.assertIn(prompt_id, (closed[0].get("discarded") or []),
                      closed[0].get("discarded"))
        check = state_schema.open_trace(trace)
        try:
            row = check.execute(
                "SELECT session_id, attribution FROM owner_messages WHERE "
                "message_id=?", (prompt_id,)).fetchone()
        finally:
            check.close()
        self.assertEqual(row["session_id"], sid, dict(row))
        self.assertEqual(row["attribution"], "governor", dict(row))


if __name__ == "__main__":
    unittest.main()
