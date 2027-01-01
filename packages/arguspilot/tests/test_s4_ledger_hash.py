#!/usr/bin/env python3
"""LED-6 R24 (G-2): a prompt event without its text hash attributes nothing.

The governor's record counts a prompt id only with the hash of the text it sent.
A record row that names no hash is not filled in from the session's own log — the
log is the agent's too — so a message under that id stays unattributed, and the
close names the id it could not use.

This node runs the real `Governor.tick()`: one lane starts, a prompt event for the
same session is written without a hash, and the host's log carries the governor's
own message plus a message under the unhashed id.
"""
import json
import sys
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


def unhashed_prompt(governor, lane, sid, prompt_id):
    """One `prompt` event of the record that names no text hash at all."""
    import clock
    import interfaces as ifc
    store = governor.store()
    conn = store.connection()
    return store.append(conn, ifc.Event(
        event_id="prompt:%s:%s" % (lane, prompt_id), kind="note",
        entity_type="prompt", entity_id=lane, at=clock.now(),
        payload={"sid": sid, "prompt_id": prompt_id, "kind": "start",
                 "at": clock.now()}),
        store.current_revision(conn, "prompt", lane))


class AnUnhashedPromptAttributesNothing(unittest.TestCase):
    """The log's own reading never stands in for the record's hash."""

    def test_a_prompt_event_without_its_hash_is_unattributed(self):
        import time
        case = world(self)
        governor = case.governor()
        started = (case.tick(governor).dispatch.get("started") or [])[0]
        sid, lane = started["session_id"], started["lane"]
        note = first_note(case, lane)
        prompt_id = note["prompt_id"]
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        legacy = "gov-legacy-001"
        unhashed_prompt(governor, lane, sid, legacy)
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text("\n".join(json.dumps(one) for one in [
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}},
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": legacy,
                         "content": "SESSION-FORGED TEXT PASSING AS GOVERNOR"}},
        ]) + "\n", encoding="utf-8")
        import state_schema
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        report = case.tick(governor)
        self.assertFalse(marker.exists(), "the session was not closed")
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
        self.assertEqual((closed[0].get("prompts") or {}).get("unhashed"),
                         [legacy], closed[0].get("prompts"))
        check = state_schema.open_trace(trace)
        try:
            names = sorted(row[0] for row in check.execute(
                "SELECT prompt_id FROM governor_prompts"))
            rows = {row["message_id"]: row["attribution"] for row in
                    check.execute("SELECT message_id, attribution FROM "
                                  "owner_messages")}
        finally:
            check.close()
        self.assertEqual(names, [prompt_id], names)
        self.assertEqual(rows.get(legacy), "unattributed", rows)


if __name__ == "__main__":
    unittest.main()
