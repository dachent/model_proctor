#!/usr/bin/env python3
"""LED-6 R8/R9 (T-1a): a reason written after the close excuses nothing.

The evidence pass takes a closed session's messages, their attribution and any
excuse from the copy of the host log and the governor's record; the session's
`trace.db` is the agent's. A reason the session writes into its own store after
the close — the column `mark_unread` also writes — is not an input: the message
stays uncovered and the pass stays incomplete until a lane input covers it.

This node runs the real `Governor.tick()`: one lane starts and ends with the
governor's prompt and a colleague's message in its log; after the close the
store excuses the colleague's message, and the pass must not read it.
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


class AReasonAfterTheCloseIsTheSessionsOwn(unittest.TestCase):
    """The store's word written after the close is never the pass's excuse."""

    def test_a_post_close_reason_leaves_the_message_uncovered(self):
        import owner_count
        import state_schema
        case = world(self)
        governor = case.governor()
        started = (case.tick(governor).dispatch.get("started") or [])[0]
        sid, lane = started["session_id"], started["lane"]
        note = first_note(case, lane)
        prompt_id = note["prompt_id"]
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        friend = "sibling-lane-msg-1"
        friend_text = "A SIBLING LANE'S MESSAGE, NOT THE OWNER'S"
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text("\n".join(json.dumps(one) for one in [
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}},
            {"type": "context.append_message", "time": later + 1000,
             "message": {"role": "user", "id": friend,
                         "content": friend_text}},
        ]) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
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
        self.assertEqual(counts["unattributed"], 1, counts)
        self.assertEqual(counts["mismatch"], 0, counts)
        before = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}])
        self.assertFalse(before["complete"], before["reasons"])
        conn = state_schema.open_trace(trace)
        try:
            conn.execute(
                "UPDATE owner_messages SET unread_reason=? WHERE message_id=?",
                ("post-close agent excuse", friend))
            conn.commit()
            written = conn.execute(
                "SELECT unread_reason FROM owner_messages WHERE message_id=?",
                (friend,)).fetchone()
        finally:
            conn.close()
        self.assertEqual(written["unread_reason"], "post-close agent excuse")
        after = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}])
        self.assertFalse(after["complete"], after["reasons"])
        entry = after["sessions"][0]
        self.assertEqual([one["id"] for one in entry["uncovered"]], [friend],
                         entry["uncovered"])
        self.assertEqual(entry["unread"], [], entry["unread"])
        covered = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}],
            [{"session": sid, "ids": [friend]}])
        self.assertTrue(covered["complete"], covered["reasons"])
        self.assertEqual(covered["sessions"][0]["unread"], [])


if __name__ == "__main__":
    unittest.main()
