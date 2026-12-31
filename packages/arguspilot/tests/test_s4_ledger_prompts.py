#!/usr/bin/env python3
"""LED-6#2/#5, LED-2#4: the governor's own prompt is a record, not "unattributed".

`core/owner_input.record_prompt` is the one writer of `trace.db:governor_prompts`,
and it had no production caller: at the close, `session_counts` counted the
governor's own start prompt as an *unattributed* owner message. The shipped path
now writes the row before each send (`dispatch._note_prompt`) and copies it into
the session's trace store at the close, where the host's log is read anyway
(`dispatch.note_prompts_into`, called from `Governor.end_session`).

This node runs the real `Governor.tick()` on the kit's smoke host, starts one
lane, ends its session with the host's own log and a fresh trace store, and
reads the trace and the count: one governor prompt, attributed, and no
unattributed message carrying the prompt's own id.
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

import adapter_doubles  # noqa: E402


class TheGovernorsPrompt(unittest.TestCase):
    """One lane, one start prompt, one session end."""

    def world(self):
        class Case(GovCase):
            def runTest(self):
                pass

        case = Case()
        case.setUp()
        self.addCleanup(case._tidy)
        return case

    def test_the_governors_own_prompt_is_in_the_trace_and_attributed(self):
        case = self.world()
        governor = case.governor()
        started = case.tick(governor).dispatch["started"]
        self.assertTrue(started, "nothing started")
        started = started[0]
        sid = started["session_id"]
        prompt_id = started["prompt"]["prompt_id"]
        # the exact text the governor sent: the note it wrote before the send
        # names the order's own file
        note = json.loads(case.conn.execute(
            "SELECT payload FROM events WHERE entity_type='prompt' AND "
            "entity_id=? ORDER BY seq DESC LIMIT 1",
            (started["lane"],)).fetchone()["payload"])
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        # the host's own log carries the governor's prompt under its own id
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": int(time.time() * 1000) + 1000,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}}) + "\n",
            encoding="utf-8")
        import state_schema
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        case.tick(governor)
        self.assertFalse(marker.exists(), "the marker was not closed")
        check = state_schema.open_trace(trace)
        try:
            prompts = [dict(one) for one in check.execute(
                "SELECT prompt_id, session_id, kind, text_hash, at FROM governor_prompts")]
        finally:
            check.close()
        self.assertEqual([one["prompt_id"] for one in prompts], [prompt_id],
                         prompts)
        self.assertEqual(prompts[0]["session_id"], sid, prompts)
        self.assertEqual(prompts[0]["kind"], "prompt", prompts)
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["owner_messages"], 0, counts)
        # an owner's message is not in this fixture's log: the shipped close
        # passes no owner ids to , so nothing here can attribute one
        self.assertEqual(counts["unattributed"], 0, counts)
        # a second tick: nothing twice (the close is one, the rows are not added)
        case.tick(governor)
        again = state_schema.open_trace(trace)
        try:
            rows = list(again.execute("SELECT prompt_id FROM governor_prompts"))
        finally:
            again.close()
        self.assertEqual(len(rows), 1, rows)


class ACopiedPromptId(unittest.TestCase):
    """The prompt's id with another text is not the governor's prompt."""

    def test_other_text_under_the_prompts_id_is_unattributed(self):
        case = TheGovernorsPrompt().world()
        governor = case.governor()
        started = case.tick(governor).dispatch["started"][0]
        sid, prompt_id = started["session_id"], started["prompt"]["prompt_id"]
        # the exact text the governor sent: the note it wrote before the send
        # names the order's own file
        note = json.loads(case.conn.execute(
            "SELECT payload FROM events WHERE entity_type='prompt' AND "
            "entity_id=? ORDER BY seq DESC LIMIT 1",
            (started["lane"],)).fetchone()["payload"])
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message",
             "time": int(time.time() * 1000) + 1000,
             "message": {"role": "user", "id": prompt_id,
                         "content": "another text under the same id"}})
            + "\n", encoding="utf-8")
        import state_schema
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        case.tick(governor)
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 0, counts)
        self.assertEqual(counts["unattributed"], 1, counts)


if __name__ == "__main__":
    unittest.main()
