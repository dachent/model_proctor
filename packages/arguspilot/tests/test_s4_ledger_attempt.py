#!/usr/bin/env python3
"""LED-6 R20 (T-4): the send is one event, with the time of the first attempt.

The governor records a prompt before it sends it; that first record is the
attempt. A lost reply settled on a later tick, or a crash that leaves only the
attempt, is still the governor's prompt: a message with that id and text after
the first attempt's time is the governor's, and a later note never moves the
time forward.

This node runs the real `Governor.tick()` on a governor whose clock is stepped:
one lane starts with the first prompt refused (the host took nothing), the log
carries the governor's message after the first attempt, tick 2 settles the same
prompt, and a second scene closes a session that holds only the attempt.
"""
import datetime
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


def stamps():
    """Four stamps a step apart, in the stores' spelling, starting near now."""
    base = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    one = lambda seconds: datetime.datetime.fromtimestamp(
        base + seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [one(0), one(120), one(240), one(300)]


def stepped(governor, fixed):
    real = governor.now

    def now(at=None):
        if at is not None:
            return real(at)
        return fixed["t"]

    governor.now = now
    return fixed


def first_note(case, lane):
    return json.loads(case.conn.execute(
        "SELECT payload FROM events WHERE entity_type='prompt' AND "
        "entity_id=? ORDER BY seq LIMIT 1", (lane,)).fetchone()["payload"])


def ms_of(stamp):
    import host_log
    return int(host_log.parse_time(stamp).timestamp()) * 1000


class TheFirstAttemptIsTheSend(unittest.TestCase):
    """A settled or crashed send is the governor's prompt after its own time."""

    def test_a_lost_reply_settled_on_tick_two_is_the_governors(self):
        import interfaces as ifc
        case = world(self)
        governor = case.governor()
        t1, t2, t3, _t4 = stamps()
        fixed = {"t": t1}
        stepped(governor, fixed)
        real = governor.host.prompt

        def lost(*args, **kwargs):
            raise ifc.InterfaceRefused("SessionHost", ifc.ADAPTER_UNKNOWN,
                                       "the reply never came back")

        governor.host.prompt = lost
        try:
            first = case.tick(governor)
        finally:
            governor.host.prompt = real
        started = (first.dispatch.get("started") or [])[0]
        sid, lane = started["session_id"], started["lane"]
        note = first_note(case, lane)
        self.assertEqual(note["at"], t1, note)
        sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": ms_of(t1) + 1000,
             "message": {"role": "user", "id": note["prompt_id"],
                         "content": sent_text}}) + "\n", encoding="utf-8")
        fixed["t"] = t2
        second = case.tick(governor)
        woken = [one for one in second.dispatch.get("woken") or ()
                 if one.get("session_id") == sid]
        self.assertTrue(woken, second.dispatch)
        import state_schema
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        fixed["t"] = t3
        case.tick(governor)
        self.assertFalse(marker.exists(), "the session was not closed")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)

    def test_a_crash_that_leaves_only_the_attempt_is_still_the_governors(self):
        import clock
        import interfaces as ifc
        import ledger
        import owner_input
        import state_schema
        case = world(self)
        governor = case.governor()
        sid = "session-attempt-1"
        t1, _t2, _t3, t4 = stamps()
        text = "THE ORDER THE HOST TOOK BEFORE THE CRASH"
        case.conn.execute("INSERT INTO sessions(sid, name, state, lane) "
                          "VALUES(?, ?, 'active', ?)",
                          (sid, ">> s7a/lane-a", "s7a/lane-a"))
        case.conn.commit()
        store = ledger.Ledger(conn=case.conn)
        store.append(case.conn, ifc.Event(
            event_id="prompt:session-attempt-1:gov-start",
            kind="note", entity_type="prompt", entity_id="s7a/lane-a",
            at=t1, payload={"sid": sid, "prompt_id": "gov-start",
                            "kind": "start", "at": t1,
                            "state": "about_to_send",
                            "text_sha256": owner_input.text_hash(text)}),
            store.current_revision(case.conn, "prompt", "s7a/lane-a"))
        folder = case.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": ms_of(t1) + 1000,
             "message": {"role": "user", "id": "gov-start",
                         "content": text}}) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        fixed = {"t": t4}
        stepped(governor, fixed)
        case.tick(governor)
        self.assertFalse(marker.exists(), "the session was not closed")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)


if __name__ == "__main__":
    unittest.main()
