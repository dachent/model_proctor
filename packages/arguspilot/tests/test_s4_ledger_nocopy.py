#!/usr/bin/env python3
"""LED-6 R9 (T-1, the root): no copy or a changed copy is never a complete pass.

The evidence pass takes a closed session's facts from the copy of the host log
in custody: the copy must be there and hash to the row the close recorded. A
copy that is gone leaves the pass incomplete and names the session and the file;
a copy whose bytes changed is refused by name (`copy_changed`), never passed.

This node runs the real `Governor.tick()`: one lane starts and ends with the
governor's prompt and a colleague's message, both covered, so the pass is
complete before the copy is taken away.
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


def close_one(case):
    """One started lane, ended with the governor's prompt and a colleague's."""
    governor = case.governor()
    started = (case.tick(governor).dispatch.get("started") or [])[0]
    sid, lane = started["session_id"], started["lane"]
    note = first_note(case, lane)
    prompt_id = note["prompt_id"]
    sent_text = Path(note["order_file"]).read_text(encoding="utf-8")
    friend = "sibling-lane-msg-1"
    later = int(time.time() * 1000) + 60000
    folder = case.roots.tmp / sid
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "wire.jsonl"
    log.write_text("\n".join(json.dumps(one) for one in [
        {"type": "context.append_message", "time": later,
         "message": {"role": "user", "id": prompt_id, "content": sent_text}},
        {"type": "context.append_message", "time": later + 1000,
         "message": {"role": "user", "id": friend,
                     "content": "A SIBLING LANE'S MESSAGE"}},
    ]) + "\n", encoding="utf-8")
    trace = folder / "trace.db"
    import state_schema
    state_schema.open_trace(trace, create=True).close()
    marker = Path(case.roots.state) / "ended" / ("%s.json" % sid)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                  "trace": str(trace)}), encoding="utf-8")
    report = case.tick(governor)
    closed = [one for one in report.sessions or () if one.get("sid") == sid][0]
    case.assertEqual(closed.get("state"), "closed", closed)
    return sid, trace, friend


def copy_of(case, sid):
    row = case.conn.execute(
        "SELECT path FROM host_log_copies WHERE sid=? ORDER BY copied_at, id "
        "DESC LIMIT 1", (sid,)).fetchone()
    return Path(row["path"])


class ACopyThatIsNotThereIsNamed(unittest.TestCase):
    """A pass with no copy is incomplete; a changed one is refused, by name."""

    def test_a_gone_copy_leaves_the_pass_incomplete_and_named(self):
        import owner_count
        case = world(self)
        sid, trace, friend = close_one(case)
        covered = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}],
            [{"session": sid, "ids": [friend]}])
        self.assertTrue(covered["complete"], covered["reasons"])
        copy = copy_of(case, sid)
        copy.unlink()
        gone = owner_count.evidence_pass(
            case.conn, [{"session": sid, "trace": str(trace)}],
            [{"session": sid, "ids": [friend]}])
        self.assertFalse(gone["complete"], gone["reasons"])
        reasons = " ".join(gone["reasons"])
        self.assertIn("session %s" % sid, reasons, reasons)
        self.assertIn("has no file", reasons, reasons)

    def test_a_changed_copy_is_refused_by_name(self):
        import owner_count
        case = world(self)
        sid, trace, friend = close_one(case)
        copy_of(case, sid).write_bytes(b'{"type": "turn.prompt"}\n')
        try:
            owner_count.evidence_pass(
                case.conn, [{"session": sid, "trace": str(trace)}],
                [{"session": sid, "ids": [friend]}])
        except owner_count.CountRefused as exc:
            self.assertEqual(exc.code, "copy_changed", exc)
            self.assertIn(sid, exc.detail or "", exc.detail)
            return
        self.fail("a changed copy was passed")


if __name__ == "__main__":
    unittest.main()
