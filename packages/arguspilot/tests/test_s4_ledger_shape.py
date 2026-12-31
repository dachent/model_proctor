#!/usr/bin/env python3
"""LED-6 R24 (G-7): the recorded hash has the form of one.

A prompt's text hash is a SHA-256 hex digest. `owner_input.record_prompt` refuses
a digest of any other shape, and the close copies only a record whose hash has
that form — a junk value is not a text hash, so the id attributes nothing and the
close names it. The trace row's own kind follows the record's: a steer stays a
steer.

This node runs the real `Governor.tick()` for the close and `record_prompt`
itself for the shape.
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


def planted(governor, lane, sid, prompt_id, kind, digest, state="sent"):
    import clock
    import interfaces as ifc
    store = governor.store()
    conn = store.connection()
    body = {"sid": sid, "prompt_id": prompt_id, "kind": kind,
            "at": clock.now(), "state": state}
    if digest is not None:
        body["text_sha256"] = digest
    return store.append(conn, ifc.Event(
        event_id="prompt:%s:%s:%s" % (lane, prompt_id, state), kind="note",
        entity_type="prompt", entity_id=lane, at=clock.now(),
        payload=body), store.current_revision(conn, "prompt", lane))


class TheHashHasTheFormOfOne(unittest.TestCase):
    """A value that is not a SHA-256 hexdigest is not a text hash."""

    def test_a_digest_of_another_shape_is_refused(self):
        import interfaces as ifc
        import owner_input
        import state_schema
        case = world(self)
        trace = case.roots.tmp / "probe" / "trace.db"
        trace.parent.mkdir(parents=True, exist_ok=True)
        conn = state_schema.open_trace(trace, create=True)
        try:
            with self.assertRaises(owner_input.CaptureRefused) as caught:
                owner_input.record_prompt(conn, "p-arb", "s-1", None, "prompt",
                                          at="2026-12-31T00:00:00Z",
                                          digest="not-a-sha256")
        finally:
            conn.close()
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID,
                         str(caught.exception))

    def test_a_junk_hash_attributes_nothing_and_a_steer_stays_a_steer(self):
        import owner_input
        import state_schema
        case = world(self)
        governor = case.governor()
        started = (case.tick(governor).dispatch.get("started") or [])[0]
        sid, lane = started["session_id"], started["lane"]
        note = first_note(case, lane)
        prompt_id = note["prompt_id"]
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        junk = "gov-bad-hash-1"
        steer = "gov-steer-1"
        steer_text = "a steer from the governor under its own id"
        planted(governor, lane, sid, junk, "start", "not-a-sha256")
        planted(governor, lane, sid, steer, "steer",
                owner_input.text_hash(steer_text))
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text("\n".join(json.dumps(one) for one in [
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": prompt_id,
                         "content": sent_text}},
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": junk,
                         "content": "A MESSAGE UNDER A HASH OF NO SHAPE"}},
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": steer,
                         "content": steer_text}},
        ]) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        report = case.tick(governor)
        self.assertFalse(marker.exists(), "the session was not closed")
        closed = [one for one in report.sessions or ()
                  if one.get("sid") == sid][0]
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 2, counts)
        self.assertEqual(counts["unattributed"], 1, counts)
        self.assertEqual((closed.get("prompts") or {}).get("unhashed"), [junk],
                         closed.get("prompts"))
        check = state_schema.open_trace(trace)
        try:
            rows = {row["prompt_id"]: row["kind"] for row in check.execute(
                "SELECT prompt_id, kind FROM governor_prompts")}
            who = {row["message_id"]: row["attribution"] for row in
                   check.execute("SELECT message_id, attribution FROM "
                                 "owner_messages")}
        finally:
            check.close()
        self.assertEqual(sorted(rows), [prompt_id, steer], rows)
        self.assertEqual(rows.get(steer), "steer", rows)
        self.assertEqual(who.get(junk), "unattributed", who)


if __name__ == "__main__":
    unittest.main()
