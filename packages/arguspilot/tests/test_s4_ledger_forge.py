#!/usr/bin/env python3
"""LED-6 R9/R21 (T-1): a row in the agent's trace.db is never an input.

At the close the session's rows are built fresh from the copy of the host log and
the governor's record; whatever the store held — an attribution the session gave
itself, an unread reason it invented, a row of no message — is thrown away and
named. A message the governor's record does not prove is `unattributed`, never
`owner`, and the evidence pass reads the copy and the record, so the session's
own rows cannot hide it.

This node runs the real `Governor.tick()`: one lane starts, its log carries the
governor's prompt and a colleague's message, and the trace already claims all
three as the owner's.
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


class AForgeInTheStoreChangesNothing(unittest.TestCase):
    """The store's own word is thrown away, named, and never counted."""

    def test_forged_owner_rows_are_thrown_away_and_the_pass_reads_the_copy(self):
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
        friend = "sibling-lane-msg-1"
        friend_text = "A SIBLING LANE'S MESSAGE, READ AS THE OWNER'S"
        ghost = "agent-forged-owner-1"
        ghost_text = "A MESSAGE THAT IS IN NO LOG AT ALL"
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text("\n".join(json.dumps(one) for one in [
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}},
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": friend,
                         "content": friend_text}},
        ]) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        conn = state_schema.open_trace(trace, create=True)
        try:
            for msg_id, text, attribution, reason in (
                    (friend, friend_text, "owner", None),
                    (prompt_id, sent_text, "owner", "a reason the agent wrote"),
                    (ghost, ghost_text, "owner", "an invented excuse")):
                conn.execute(
                    "INSERT INTO owner_messages(message_id, session_id, at, "
                    "turn_position, text_hash, prompt_id, attribution, lane, "
                    "source, unread_reason) VALUES(?, ?, ?, NULL, ?, NULL, ?, "
                    "NULL, 'host_log', ?)",
                    (msg_id, sid,
                     time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     owner_input.text_hash(text), attribution, reason))
            conn.commit()
        finally:
            conn.close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        report = case.tick(governor)
        self.assertFalse(marker.exists(), "the forged rows blocked the close")
        closed = [one for one in report.sessions or ()
                  if one.get("sid") == sid][0]
        self.assertEqual(closed.get("state"), "closed", closed)
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["owner_messages"], 0, counts)
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 1, counts)
        self.assertEqual(counts["mismatch"], 0, counts)
        self.assertEqual(sorted(closed.get("discarded") or []),
                         sorted([friend, ghost, prompt_id]),
                         closed.get("discarded"))
        check = state_schema.open_trace(trace)
        try:
            rows = {row["message_id"]: dict(row) for row in check.execute(
                "SELECT message_id, attribution, unread_reason "
                "FROM owner_messages")}
        finally:
            check.close()
        self.assertEqual(sorted(rows), sorted([friend, prompt_id]), rows)
        self.assertEqual(rows[prompt_id]["attribution"], "governor", rows)
        self.assertEqual(rows[friend]["attribution"], "unattributed", rows)
        self.assertIsNone(rows[friend]["unread_reason"], rows)
        passed = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}])
        self.assertFalse(passed["complete"], passed["reasons"])
        entry = passed["sessions"][0]
        self.assertEqual(entry["governor"], [prompt_id], entry["governor"])
        self.assertEqual([one["id"] for one in entry["uncovered"]], [friend],
                         entry["uncovered"])


if __name__ == "__main__":
    unittest.main()
