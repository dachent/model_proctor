#!/usr/bin/env python3
"""LED-6 R9/R20 (T-2): no prompt in the record means no governor prompt.

The evidence pass asks `control.db` and nothing else: a session the governor's
record holds no prompt event for has no governor prompt, so a row the session
writes into its own `trace.db:governor_prompts` afterwards is not one — the
message stays unattributed and uncovered.

This node runs the real `Governor.tick()`: an imported session (a row in the
register, no prompt ever recorded there) is closed from an ended marker, a forged
prompt row is written after the close, and the pass is read.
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

SID = "session-imported-1"


def world(case):
    class Harness(GovCase):
        def runTest(self):
            pass

    made = Harness()
    made.setUp()
    case.addCleanup(made._tidy)
    return made


class NoRecordedPromptIsNoGovernorPrompt(unittest.TestCase):
    """A session's own prompt row attributes nothing when the record is silent."""

    def test_a_forged_prompt_row_of_a_recordless_session_attributes_nothing(self):
        import owner_count
        import owner_input
        import state_schema
        case = world(self)
        governor = case.governor()
        case.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane) VALUES(?, ?, "
            "'active', ?)", (SID, ">> s7a/lane-a", "s7a/lane-a"))
        case.conn.commit()
        later = int(time.time() * 1000) + 60000
        text = "AN EXTERNAL MESSAGE NO RECORD PROVES"
        folder = case.roots.tmp / SID
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": "external-1",
                         "content": text}}) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % SID)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": SID, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        case.tick(governor)
        self.assertFalse(marker.exists(), "the session was not closed")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (SID,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 0, counts)
        self.assertEqual(counts["unattributed"], 1, counts)
        conn = state_schema.open_trace(trace)
        try:
            conn.execute(
                "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                "text_hash, kind) VALUES(?, ?, ?, ?, ?)",
                ("external-1", SID,
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 owner_input.text_hash(text), "prompt"))
            conn.commit()
        finally:
            conn.close()
        passed = owner_count.evidence_pass(
            case.conn, [{"session": SID, "trace": str(trace)}])
        self.assertFalse(passed["complete"], passed["reasons"])
        entry = passed["sessions"][0]
        self.assertEqual(entry["governor"], [], entry["governor"])
        self.assertEqual([one["id"] for one in entry["uncovered"]],
                         ["external-1"], entry["uncovered"])


if __name__ == "__main__":
    unittest.main()
