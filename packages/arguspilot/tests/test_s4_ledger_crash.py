#!/usr/bin/env python3
"""LED-6 R20/R24: a crash inside the close, and a record that cannot be read.

The close's steps run again on the next tick when the close itself fails: the
governor's record is copied over the trace once (a second copy changes nothing),
the capture runs again, and the count is the same — nothing twice, nothing
withdrawn. A prompt whose recorded time cannot be read is held out of the trace
and named, never written with a time of its own.

This node runs the real `Governor.tick()`: the first close raises inside
`owner_count.close_session`, the second tick closes; a second prompt event's time
cannot be read.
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


def no_time_prompt(governor, lane, sid, prompt_id, digest):
    import clock
    import interfaces as ifc
    store = governor.store()
    conn = store.connection()
    return store.append(conn, ifc.Event(
        event_id="prompt:%s:%s" % (lane, prompt_id), kind="note",
        entity_type="prompt", entity_id=lane, at=clock.now(),
        payload={"sid": sid, "prompt_id": prompt_id, "kind": "start",
                 "at": "not-a-time", "state": "sent",
                 "text_sha256": digest}),
        store.current_revision(conn, "prompt", lane))


class ACrashInTheClose(unittest.TestCase):
    """The second tick closes once, and the record is copied once."""

    def test_a_failed_close_is_replayed_with_nothing_twice_or_withdrawn(self):
        import interfaces as ifc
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
        unread = "gov-no-time-1"
        unread_text = "A MESSAGE UNDER A PROMPT WITH NO READABLE TIME"
        no_time_prompt(governor, lane, sid, unread,
                       owner_input.text_hash(unread_text))
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text("\n".join(json.dumps(one) for one in [
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}},
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": unread,
                         "content": unread_text}},
        ]) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        real = owner_count.close_session

        def fails(*args, **kwargs):
            raise owner_count.CountRefused(ifc.SCHEMA_REFUSED, "close_session",
                                           "the store did not answer")

        owner_count.close_session = fails
        try:
            first = case.tick(governor)
        finally:
            owner_count.close_session = real
        failed = [one for one in first.sessions or ()
                  if one.get("sid") == sid]
        self.assertTrue(failed, first.sessions)
        self.assertEqual(failed[0].get("state"), "failed", failed[0])
        self.assertTrue(marker.exists(), "the marker was moved by a failed close")
        second = case.tick(governor)
        self.assertFalse(marker.exists(), "the replay did not close")
        closed = [one for one in second.sessions or ()
                  if one.get("sid") == sid][0]
        self.assertEqual(closed.get("state"), "closed", closed)
        self.assertEqual((closed.get("prompts") or {}).get("skipped"), [unread],
                         closed.get("prompts"))
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 1, counts)
        self.assertEqual(case.conn.execute(
            "SELECT COUNT(*) FROM session_counts WHERE sid=?",
            (sid,)).fetchone()[0], 1)
        check = state_schema.open_trace(trace)
        try:
            names = sorted(row[0] for row in check.execute(
                "SELECT prompt_id FROM governor_prompts"))
            who = {row["message_id"]: row["attribution"] for row in
                   check.execute("SELECT message_id, attribution FROM "
                                 "owner_messages")}
        finally:
            check.close()
        self.assertEqual(names, [prompt_id], "the record was copied twice")
        self.assertEqual(who.get(unread), "unattributed", who)
        case.tick(governor)
        again = case.conn.execute(
            "SELECT COUNT(*) FROM session_counts WHERE sid=?",
            (sid,)).fetchone()[0]
        self.assertEqual(again, 1, "a third tick closed the session again")


if __name__ == "__main__":
    unittest.main()
