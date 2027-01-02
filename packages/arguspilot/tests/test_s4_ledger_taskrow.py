#!/usr/bin/env python3
"""LED-6 R9/R21 (T-1b): a `task:` row the session wrote is not the owner's.

At the close every row of the session's `owner_messages` is rebuilt from the
copy of the host log and the governor's record — a `task:` id included. The
host's notice for a `task:` id is not a person's message, so a pre-seeded row
for one is thrown away and named, never kept with its attribution or its unread
reason; nobody's count gains an owner message the log does not hold.

This node runs the real `Governor.tick()`: one lane starts, its log carries the
governor's prompt and a `turn.prompt` notice (`origin: task`), and the trace
already claims the notice id as the owner's, with a reason.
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


class ATaskRowIsRebuiltNotKept(unittest.TestCase):
    """The notice id is the host's, and the close owes it no stored row."""

    def test_a_task_row_claimed_as_the_owners_is_thrown_away(self):
        import owner_count
        import owner_input
        import state_schema
        case = world(self)
        governor = case.governor()
        started = (case.tick(governor).dispatch.get("started") or [])[0]
        sid, lane = started["session_id"], started["lane"]
        note = first_note(case, lane)
        prompt_id = note["prompt_id"]
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        forged_id = "task:forged-notice-1"
        forged_text = "A HOST NOTICE THE SESSION CALLED THE OWNER'S"
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text("\n".join(json.dumps(one) for one in [
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}},
            {"type": "turn.prompt", "agentId": "main", "turnId": 0,
             "promptId": forged_id, "origin": {"kind": "task"},
             "time": later + 1000,
             "input": [{"type": "text", "text": forged_text}]},
        ]) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        conn = state_schema.open_trace(trace, create=True)
        try:
            conn.execute(
                "INSERT INTO owner_messages(message_id, session_id, at, "
                "turn_position, text_hash, prompt_id, attribution, lane, "
                "source, unread_reason) VALUES(?, ?, ?, NULL, ?, NULL, "
                "'owner', NULL, 'host_log', ?)",
                (forged_id, sid,
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 owner_input.text_hash(forged_text),
                 "pre-close forged excuse"))
            conn.commit()
        finally:
            conn.close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        report = case.tick(governor)
        closed = [one for one in report.sessions or ()
                  if one.get("sid") == sid][0]
        self.assertEqual(closed.get("state"), "closed", closed)
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["owner_messages"], 0, counts)
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)
        self.assertEqual(counts["mismatch"], 0, counts)
        self.assertIn(forged_id, closed.get("discarded") or [], closed)
        check = state_schema.open_trace(trace)
        try:
            rows = {row["message_id"]: dict(row) for row in check.execute(
                "SELECT message_id, attribution, unread_reason "
                "FROM owner_messages")}
        finally:
            check.close()
        self.assertEqual(sorted(rows), [prompt_id], rows)
        self.assertEqual(rows[prompt_id]["attribution"], "governor", rows)
        passed = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}])
        self.assertTrue(passed["complete"], passed["reasons"])
        entry = passed["sessions"][0]
        self.assertEqual(entry["total"], 0, entry)
        self.assertEqual(entry["governor"], [prompt_id], entry)
        self.assertNotIn(forged_id, entry["unread"], entry["unread"])


if __name__ == "__main__":
    unittest.main()
