#!/usr/bin/env python3
"""LED-6: a mid-turn owner steer is captured at the close, and the count agrees.

The reviewer's row (lanes/s1/recut-rc-2.md, LED-6#1) said that dropping mid-turn
steer messages at the host-log reader left the named coverage methods green:
they were handed a prompt and its appended copy, never a steer the host wrote
once. This node closes a session whose only record of the owner's mid-turn steer
is a `prompt.steered`, through the shipped `Governor.end_session` path the tick
takes (`capture(final=True)` before `close_session`), and reads the store and the
close's own comparison: the steer's row is there, in its running turn, and the
session's count equals the raw role count of the host log (the independent
oracle), so the cut that drops the steer is a mismatch and not a quiet one.

Run: python -m unittest test_proof2_owner_midturn -v
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import state_schema  # noqa: E402

SID = "sess-midturn"

#: The owner's prompt, a steer inside its running turn (one `prompt.steered`
#: record, the host's own shape: no origin, one id), and the turn's end.
LOG = "\n".join(json.dumps(one) for one in (
    {"type": "turn.prompt", "agentId": "main", "promptId": "m-1",
     "input": [{"type": "text", "text": "start the task"}],
     "origin": {"kind": "user"}, "turnId": 0, "time": 1000},
    {"type": "prompt.steered", "agentId": "main", "messageId": "m-2",
     "content": [{"type": "text", "text": "no, the other file"}],
     "activePromptId": "p-run", "time": 1600},
    {"type": "turn.ended", "agentId": "main", "turnId": 0,
     "reason": "completed", "time": 2000, "steps": 2},
)) + "\n"


class MidTurn(GovCase):
    def _session(self, sid):
        log = self.roots.tmp / sid / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(LOG, encoding="utf-8")
        trace = log.parent / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        self.conn.execute("INSERT INTO sessions(sid, name, state, lane) VALUES("
                          "?, ?, 'active', ?)",
                          (sid, ">> s7a/lane-a", "s7a/lane-a"))
        self.conn.commit()
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}), encoding="utf-8")
        return log, trace

    def test_an_owner_midturn_steer_is_captured_and_the_count_is_the_logs(self):
        _log, trace = self._session(SID)
        report = self.tick(self.governor())
        closed = report.sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        self.assertEqual(closed["comparison"]["match"], True, closed)
        self.assertEqual(closed["comparison"]["distinct"], 2,
                         closed["comparison"])
        self.assertEqual(closed["comparison"]["store_count"], 2,
                         closed["comparison"])
        self.assertEqual(closed["comparison"]["missing_in_store"], [],
                         closed["comparison"])
        row = self.conn.execute("SELECT * FROM session_counts WHERE sid=?",
                                (SID,)).fetchone()
        self.assertEqual(row["mismatch"], 0)
        self.assertEqual(row["owner_messages"] + row["governor_prompts"]
                         + row["unattributed"], 2, dict(row))
        conn = state_schema.open_trace(trace)
        try:
            rows = {one["message_id"]: dict(one) for one in conn.execute(
                "SELECT * FROM owner_messages")}
        finally:
            conn.close()
        self.assertEqual(sorted(rows), ["m-1", "m-2"])
        self.assertEqual(rows["m-2"]["turn_position"], 0,
                         "the steer is not in the running turn")
        self.assertEqual(rows["m-2"]["attribution"], "unattributed",
                         "a user message that matches no recorded prompt id is "
                         "unattributed, never the owner's")


if __name__ == "__main__":
    unittest.main()
