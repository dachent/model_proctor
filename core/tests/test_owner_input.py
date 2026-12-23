#!/usr/bin/env python3
"""S2-P09 — the LED-6 capture of owner input, mid-turn steering included.

Acceptance items (`docs/steps/S2-P09.md`, plan OM1-01/LED-6), with the test that
proves each:

  * `led-6-midturn-captured-count` — Count::test_midturn_input_is_captured_and_
    the_count_matches_the_host_log: a steer delivered while a turn runs is its
    own row with its turn position, the text is never stored, a second run adds
    nothing, and the independent count on the same log has the same ids.
  * `led-6-governor-prompt-id-attribution` — Attribution::test_a_steer_is_matched
    _by_id_and_two_others_are_unattributed: one owner input, one governor steer
    and one sibling lane's message; the steer is the governor's by id, the other
    two are unattributed (2, not "owner 1").
  * `led-6-copied-prompt-id-unattributed` — Attribution::test_a_copied_prompt_id
    _with_other_text_is_unattributed (5.1 Neon R24).

Fixtures are invented in the shape of `harnesses/kimi-code/replay/behaviour/`
(`led6-owner-input-midturn`, `ses1-steer-became-turn-spike`); no real session id,
message or path is used, and no text of a log is written to the store.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import owner_count  # noqa: E402
import owner_input  # noqa: E402
import state_schema as schema  # noqa: E402

SESSION = "00000000-1111-2222-3333-444444444444"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt(msg_id, text="run the tests", origin="user", turn=0, at=1000):
    record = {"type": "turn.prompt", "agentId": "main",
              "input": [{"type": "text", "text": text}],
              "origin": {"kind": origin}, "turnId": turn, "time": at}
    if msg_id is not None:
        record["promptId"] = msg_id
    return record


def steer(msg_id, text="also check the second file", at=2000, active="p-run"):
    """A steer: the host carries no origin on it (SES-1, S3's measured wire)."""
    return {"type": "prompt.steered", "agentId": "main",
            "content": [{"type": "text", "text": text}],
            "messageId": msg_id, "activePromptId": active, "time": at}


def appended(msg_id, text="the same message, appended", origin="user",
             role="user", at=1500):
    return {"type": "context.append_message", "agentId": "main",
            "message": {"role": role, "id": msg_id,
                        "content": [{"type": "text", "text": text}],
                        "origin": {"kind": origin}}, "time": at}


def ended(turn=0, reason="completed", at=2500, steps=3):
    return {"type": "turn.ended", "agentId": "main", "turnId": turn,
            "reason": reason, "time": at, "steps": steps}


def injected(msg_id="m-host-1", at=900):
    """A host injection: user role, host origin, never a person's message."""
    return {"type": "context.append_message", "agentId": "main",
            "message": {"role": "user", "id": msg_id,
                        "content": [{"type": "text", "text": "<reminder/>"}],
                        "origin": {"kind": "injection"}}, "time": at}


def write_log(path, records, encoding="utf-8", newline="\n"):
    path.write_text("".join(json.dumps(record) + newline for record in records),
                    encoding=encoding)
    return path


def _make_junction(link, target):
    """A directory junction (no privilege needed, unlike a symlink)."""
    if os.name != "nt":
        return False
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    return result.returncode == 0


def _hold(case, path, seconds):
    """Hold `path` open with share mode 0, the way Windows locks a file."""
    if os.name != "nt":
        case.skipTest("sharing on Windows")
    import ctypes
    import threading
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                     ctypes.c_uint32, ctypes.c_void_p,
                                     ctypes.c_uint32, ctypes.c_uint32,
                                     ctypes.c_void_p]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    case.assertNotIn(handle, (None, ctypes.c_void_p(-1).value))
    state = {"closed": False}

    def release():
        if not state["closed"]:
            state["closed"] = True
            kernel32.CloseHandle(handle)
    timer = threading.Timer(seconds, release)
    timer.start()
    case.addCleanup(timer.join, 5)
    case.addCleanup(release)
    return release


class _Base(unittest.TestCase):
    def setUp(self):
        # resolved: an 8.3 TEMP name would make every path in this file short
        self.tmp = Path(tempfile.mkdtemp(
            prefix="bvh-p09-owner-input-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log_path = self.tmp / "wire" / "main.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.trace = self.tmp / "sessions" / SESSION / "trace.db"
        self.trace.parent.mkdir(parents=True, exist_ok=True)
        self.conn = schema.open_trace(self.trace, create=True)
        self.addCleanup(self.conn.close)

    def log(self, records, encoding="utf-8", newline="\n"):
        return write_log(self.log_path, records, encoding=encoding, newline=newline)

    def rows(self):
        return {row["message_id"]: dict(row) for row in self.conn.execute(
            "SELECT * FROM owner_messages ORDER BY at, message_id")}

    def capture(self, records, owners=(), session=SESSION, **kwargs):
        path = self.log(records)
        return owner_input.capture(self.conn, session, path, owners=owners,
                                   **kwargs)


class Capture(_Base):
    def test_a_record_that_is_not_an_object_refuses(self):
        self.log_path.write_text('{"type": "turn.prompt"}\n[]\n', encoding="utf-8")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, self.log_path)
        self.assertEqual(caught.exception.code, "log_unreadable")

    def test_a_missing_log_refuses(self):
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, self.tmp / "not-there.jsonl")
        self.assertEqual(caught.exception.code, "log_missing")

    def test_an_empty_log_refuses(self):
        self.log_path.write_text("", encoding="utf-8")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, self.log_path)
        self.assertEqual(caught.exception.code, "log_empty")

    def test_a_half_last_line_is_named_not_parsed(self):
        self.log_path.write_text(json.dumps(prompt("m-1")) + "\n" +
                                 '{"type": "prompt.steer', encoding="utf-8")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, self.log_path)
        self.assertEqual(caught.exception.code, "log_truncated")

    def test_a_log_reached_through_a_junction_is_refused(self):
        target = self.tmp / "real-logs"
        target.mkdir()
        write_log(target / "main.jsonl", [prompt("m-1")])
        link = self.tmp / "linked-logs"
        if not _make_junction(link, target):
            self.skipTest("this filesystem cannot make a junction")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, link / "main.jsonl")
        self.assertEqual(caught.exception.code, "log_refused")

    def test_a_locked_log_is_lock_held(self):
        self.log([prompt("m-1")])
        hold = _hold(self, self.log_path, 0.4)
        try:
            with self.assertRaises(owner_input.CaptureRefused) as caught:
                owner_input.capture(self.conn, SESSION, self.log_path)
        finally:
            hold()
        self.assertEqual(caught.exception.code, "log_locked")

    def test_a_message_with_no_id_is_named_and_the_others_are_stored(self):
        """Q3 (lead): reported, never skipped; the session is not lost."""
        result = self.capture([prompt("m-1", at=1000),
                               prompt(None, text="no id on it", at=1200),
                               steer("m-2", at=1400)])
        self.assertEqual(sorted(self.rows()), ["m-1", "m-2"])
        self.assertEqual(len(result["without_id"]), 1)
        named = result["without_id"][0]
        self.assertEqual(named["position"], 2)
        self.assertEqual(named["text_hash"], sha("no id on it"))
        self.assertIsNotNone(named["at"])
        log = owner_count.read_log(self.log_path)
        self.assertEqual(log["without_id"], 1)
        self.assertFalse(owner_count.compare(log, set(self.rows()))["match"],
                         "an id-less message makes the count a mismatch")

    def test_an_agent_id_and_a_turn_are_read_from_the_log(self):
        self.capture([prompt("m-1", turn=4), ended(4, "cancelled", at=2600)])
        turn = dict(self.conn.execute(
            "SELECT * FROM turns WHERE turn_id='4'").fetchone())
        self.assertEqual(turn["outcome"], "cancelled")
        self.assertEqual(turn["steps"], 3)
        self.assertIsNotNone(turn["closed_at"])


class Count(_Base):
    def test_midturn_input_is_captured_and_the_count_matches_the_host_log(self):
        """The named item: a steer inside a running turn is its own row."""
        records = [prompt("m-1", "start the task", turn=0, at=1000),
                   appended("m-1", "start the task", at=1000),
                   steer("m-2", "no, the other file", at=1600),
                   ended(0, "completed", at=2000),
                   prompt("m-3", "continue", turn=1, at=3000)]
        result = self.capture(records)
        rows = self.rows()
        self.assertEqual(sorted(rows), ["m-1", "m-2", "m-3"])
        self.assertEqual(result["messages"], 3)
        self.assertEqual(rows["m-2"]["turn_position"], 0,
                         "the steer arrived inside turn 0")
        self.assertEqual(rows["m-3"]["turn_position"], 1)
        self.assertEqual(rows["m-1"]["text_hash"], sha("start the task"))
        self.assertNotIn("no, the other file",
                         json.dumps([row for row in rows.values()], default=str),
                         "the text itself is never stored")

        log = owner_count.read_log(self.log_path)
        self.assertEqual(log["count"], 3)
        self.assertEqual(sorted(log["ids"]), ["m-1", "m-2", "m-3"])
        comparison = owner_count.compare(log, set(rows))
        self.assertTrue(comparison["match"], comparison)
        self.assertEqual(comparison["missing_in_store"], [])
        self.assertEqual(comparison["missing_in_log"], [])

        again = self.capture(records)
        self.assertEqual(again["added"], [])
        self.assertEqual(len(self.rows()), 3, "a second run adds nothing")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM host_events").fetchone()[0],
            again["events"], "a second run adds no host event either")

    def test_a_stored_row_with_other_data_is_refused(self):
        records = [prompt("m-1")]
        self.capture(records, owners={"m-1"})
        self.assertEqual(self.rows()["m-1"]["attribution"], "owner")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            self.capture(records)
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)


class Attribution(_Base):
    def test_a_steer_is_matched_by_id_and_two_others_are_unattributed(self):
        """The named item: 2 unattributed, not "owner 1" (R21)."""
        self.assertEqual(owner_input.record_prompt(
            self.conn, "p-gov-1", SESSION, "go and read the file", "steer"),
            {"prompt_id": "p-gov-1", "already": False})
        rows = self.capture([
            prompt("p-gov-1", "go and read the file", at=1000),
            appended("m-owner-1", "actually, read the other file", at=1200),
            steer("m-sib-1", "same thing from another lane", at=1300)]).get("added")
        stored = self.rows()
        self.assertEqual(sorted(stored), ["m-owner-1", "m-sib-1", "p-gov-1"])
        self.assertEqual(stored["p-gov-1"]["attribution"], "governor")
        self.assertEqual(stored["p-gov-1"]["prompt_id"], "p-gov-1")
        self.assertEqual(stored["m-owner-1"]["attribution"], "unattributed")
        self.assertEqual(stored["m-sib-1"]["attribution"], "unattributed")
        self.assertEqual(sorted(rows), ["m-owner-1", "m-sib-1", "p-gov-1"])

    def test_a_copied_prompt_id_with_other_text_is_unattributed(self):
        """The named item (5.1 Neon R24): one id, two texts, no attribution."""
        owner_input.record_prompt(self.conn, "p-gov-1", SESSION,
                                  "go and read the file", "prompt")
        self.capture([prompt("p-gov-1", "go and read the file", at=1000),
                      steer("p-gov-1", "now delete the branch", at=1100)])
        stored = self.rows()
        self.assertEqual(stored["p-gov-1"]["attribution"], "unattributed")
        self.assertEqual(stored["p-gov-1"]["text_hash"],
                         sha("go and read the file"),
                         "the first occurrence's hash is the stored one")
        log = owner_count.read_log(self.log_path)
        self.assertEqual(log["doubles"], ["p-gov-1"])
        self.assertFalse(owner_count.compare(log, set(stored))["match"],
                         "an id with two texts is a mismatch, never a pass")

    def test_a_prompt_and_its_appended_copy_are_one_message(self):
        """The host's two record kinds for one message: one first use, governor."""
        owner_input.record_prompt(self.conn, "p-gov-1", SESSION,
                                  "go and read the file", "prompt")
        self.capture([prompt("p-gov-1", "go and read the file", at=1000),
                      appended("p-gov-1", "go and read the file", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")
        self.assertEqual(len(self.rows()), 1)

    def test_a_same_kind_second_entry_with_the_recorded_id_is_unattributed(self):
        """R24: a lane copying id and text looks like a second prompt."""
        owner_input.record_prompt(self.conn, "p-gov-1", SESSION,
                                  "go and read the file", "prompt")
        self.capture([prompt("p-gov-1", "go and read the file", at=1000),
                      prompt("p-gov-1", "go and read the file", at=1100)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed",
                         "the log cannot tell a copy from a second send")

    def test_a_single_message_that_copies_a_prompt_id_is_unattributed(self):
        """One message, a recorded id, other text: the id does not attribute it."""
        other = self.tmp / "sessions" / "copy" / "trace.db"
        other.parent.mkdir(parents=True, exist_ok=True)
        second = schema.open_trace(other, create=True)
        self.addCleanup(second.close)
        owner_input.record_prompt(second, "p-gov-2", SESSION,
                                  "go and read the file", "prompt")
        owner_input.capture(second, SESSION,
                            self.log([steer("p-gov-2", "now delete the branch")]))
        row = second.execute("SELECT * FROM owner_messages "
                             "WHERE message_id='p-gov-2'").fetchone()
        self.assertEqual(row["attribution"], "unattributed")
        self.assertEqual(row["prompt_id"], "p-gov-2", "the claim is still recorded")

    def test_an_id_with_two_texts_is_never_the_owner(self):
        """The two-texts rule comes before the second source too."""
        self.capture([prompt("m-1", "first", at=1000),
                      appended("m-1", "second", at=1100)],
                     owners={"m-1"})
        self.assertEqual(self.rows()["m-1"]["attribution"], "unattributed")

    def test_an_id_in_the_second_source_is_the_owner(self):
        self.capture([appended("m-owner-1", "read the other file")],
                     owners={"m-owner-1"})
        self.assertEqual(self.rows()["m-owner-1"]["attribution"], "owner")
        self.assertEqual(self.rows()["m-owner-1"]["prompt_id"], None)

    def test_a_recorded_id_from_another_session_is_unattributed(self):
        owner_input.record_prompt(self.conn, "p-gov-1", "another-session",
                                  "go and read the file", "prompt")
        self.capture([prompt("p-gov-1", "go and read the file")])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")

    def test_an_unknown_origin_is_kept_never_dropped(self):
        """R21: a user message nobody can place is listed, not skipped."""
        self.capture([prompt("m-1", origin="mystery"), injected()])
        stored = self.rows()
        self.assertEqual(sorted(stored), ["m-1"])
        self.assertEqual(stored["m-1"]["attribution"], "unattributed")

    def test_a_recorded_prompt_is_idempotent_then_refused_with_other_text(self):
        first = owner_input.record_prompt(self.conn, "p-1", SESSION, "same", "prompt")
        again = owner_input.record_prompt(self.conn, "p-1", SESSION, "same", "prompt")
        self.assertFalse(first["already"])
        self.assertTrue(again["already"])
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.record_prompt(self.conn, "p-1", SESSION, "other", "prompt")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        with self.assertRaises(owner_input.CaptureRefused) as kind:
            owner_input.record_prompt(self.conn, "p-2", SESSION, "same", "notice")
        self.assertEqual(kind.exception.code, ifc.REQUEST_INVALID)

    def test_mark_unread_names_an_unknown_id(self):
        self.capture([prompt("m-1")])
        owner_input.mark_unread(self.conn, SESSION, ["m-1"], "no lane input read it")
        self.assertEqual(self.rows()["m-1"]["unread_reason"],
                         "no lane input read it")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.mark_unread(self.conn, SESSION, ["m-elsewhere"], "a reason")
        self.assertEqual(caught.exception.code, ifc.REQUEST_NOT_BOUND)


class Store(_Base):
    def test_a_control_store_is_not_a_trace_store(self):
        control = schema.open_control(self.tmp / "state" / "control.db",
                                      create=True)
        self.addCleanup(control.close)
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(control, SESSION, self.log([prompt("m-1")]))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_a_closed_connection_refuses(self):
        self.conn.close()
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, self.log([prompt("m-1")]))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_locked_store_is_lock_held(self):
        other = schema.open_trace(self.trace, create=False)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        self.addCleanup(other.execute, "ROLLBACK")
        self.conn.execute("PRAGMA busy_timeout=100")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            self.capture([prompt("m-1")])
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)


if __name__ == "__main__":
    unittest.main()
