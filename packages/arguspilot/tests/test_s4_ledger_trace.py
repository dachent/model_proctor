#!/usr/bin/env python3
"""LED-6 R9/R20 (G-1): the session's trace store is an output, never the source.

`trace.db` is written by the agent, so a row in `governor_prompts` is not
evidence the governor sent anything. The record of what it sent is `control.db`'s
prompt events: at the close they are copied over the trace's rows and a row they
do not name is foreign and removed, named in the close's own body; the count and
the evidence pass ask the record, so a message the session claims is the
governor's is unattributed and uncovered.

This node runs the real `Governor.tick()`: one lane starts, its session's trace
already holds a prompt row for a message the governor never sent, the host's log
carries both messages, and the close is read for the count, the trace and the
pass.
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
    """A kit root whose class is not module-level (discovery must not see it)."""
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


def message(msg_id, text, at_ms):
    return {"type": "context.append_message", "time": at_ms,
            "message": {"role": "user", "id": msg_id, "content": text}}


def write_log(case, sid, records):
    folder = case.roots.tmp / sid
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "wire.jsonl"
    log.write_text("\n".join(json.dumps(one) for one in records) + "\n",
                   encoding="utf-8")
    return log


def write_marker(case, sid, log, trace):
    marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                  "trace": str(trace)}), encoding="utf-8")
    return marker


class TheGovernorsRecordIsTheSource(unittest.TestCase):
    """A row the governor's own record does not name attributes nothing."""

    def test_a_forged_trace_prompt_attributes_nothing_and_is_named(self):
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
        forged = "agent-forged-prompt-999"
        forged_text = "THE AGENT'S OWN MESSAGE PASSED OFF AS THE GOVERNOR'S"
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        trace = folder / "trace.db"
        conn = state_schema.open_trace(trace, create=True)
        try:
            conn.execute(
                "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                "text_hash, kind) VALUES(?, ?, ?, ?, ?)",
                (forged, sid, time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                            time.gmtime()),
                 owner_input.text_hash(forged_text), "prompt"))
            conn.commit()
        finally:
            conn.close()
        later = int(time.time() * 1000) + 60000
        log = write_log(case, sid, [message(prompt_id, sent_text, later),
                                    message(forged, forged_text, later)])
        marker = write_marker(case, sid, log, trace)
        report = case.tick(governor)
        self.assertFalse(marker.exists(), "the forged row blocked the close")
        closed = [one for one in report.sessions or ()
                  if one.get("sid") == sid]
        self.assertTrue(closed, report.sessions)
        self.assertEqual(closed[0].get("state"), "closed", closed[0])
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 1, counts)
        self.assertEqual((closed[0].get("prompts") or {}).get("foreign"),
                         [forged], closed[0].get("prompts"))
        check = state_schema.open_trace(trace)
        try:
            names = sorted(row[0] for row in check.execute(
                "SELECT prompt_id FROM governor_prompts"))
            rows = {row["message_id"]: row["attribution"] for row in
                    check.execute("SELECT message_id, attribution FROM "
                                  "owner_messages")}
        finally:
            check.close()
        self.assertEqual(names, [prompt_id],
                         "the trace kept a row control.db does not name")
        self.assertEqual(rows.get(forged), "unattributed", rows)
        self.assertEqual(rows.get(prompt_id), "governor", rows)
        # the agent can write its trace after the close too: the pass asks the
        # record, so the row returns and still attributes nothing
        check = state_schema.open_trace(trace)
        try:
            check.execute(
                "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                "text_hash, kind) VALUES(?, ?, ?, ?, ?)",
                (forged, sid, time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                            time.gmtime()),
                 owner_input.text_hash(forged_text), "prompt"))
            check.commit()
        finally:
            check.close()
        passed = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}])
        self.assertFalse(passed["complete"], passed["reasons"])
        entry = passed["sessions"][0]
        self.assertEqual(entry["governor"], [prompt_id], entry["governor"])
        self.assertEqual([one["id"] for one in entry["uncovered"]], [forged],
                         entry["uncovered"])
        self.assertTrue(any(forged in note for note in passed["notes"]),
                        passed["notes"])


if __name__ == "__main__":
    unittest.main()
