#!/usr/bin/env python3
"""S2-P09 — the LED-6 capture of owner input, mid-turn steering included.

Acceptance items (`docs/steps/S2-P09.md`), with the test that proves each:

  * `led-6-midturn-captured-count` — Count::test_midturn_input_is_captured_and_
    the_count_matches_the_host_log.
  * `led-6-governor-prompt-id-attribution` — Attribution::test_a_steer_is_matched
    _by_id_and_two_others_are_unattributed.
  * `led-6-copied-prompt-id-unattributed` — Attribution::test_a_copied_prompt_id
    _with_other_text_is_unattributed.

Fixtures are invented in the shape of `harnesses/kimi-code/replay/behaviour/`; no
real session id, message or path is used, and no text of a log is stored.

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
import host_log  # noqa: E402
import owner_count  # noqa: E402
import owner_input  # noqa: E402
import session_import  # noqa: E402
import state_schema as schema  # noqa: E402

SESSION = "00000000-1111-2222-3333-444444444444"
GOVERNOR_AT = "1970-01-01T00:00:00+00:00"


def sha(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def prompt(msg_id, text="run the tests", origin="user", turn=0, at=1000):
    record = {"type": "turn.prompt", "agentId": "main",
              "input": [{"type": "text", "text": text}],
              "origin": {"kind": origin}, "turnId": turn}
    record["time"] = at
    if at is None:
        record.pop("time")
    if msg_id is not None:
        record["promptId"] = msg_id
    return record


def steer(msg_id, text="also check the second file", at=2000, active="p-run"):
    """A steer: the host carries no origin on it (SES-1, S3's measured wire)."""
    record = {"type": "prompt.steered", "agentId": "main",
              "content": [{"type": "text", "text": text}],
              "activePromptId": active}
    record["time"] = at
    if at is None:
        record.pop("time")
    if msg_id is not None:
        record["messageId"] = msg_id
    return record


def appended(msg_id, text="the same message, appended", origin="user",
             role="user", at=1500):
    message = {"role": role,
               "content": [{"type": "text", "text": text}]}
    if msg_id is not None:
        message["id"] = msg_id
    if origin is not None:
        message["origin"] = {"kind": origin}
    record = {"type": "context.append_message", "agentId": "main",
              "message": message}
    record["time"] = at
    if at is None:
        record.pop("time")
    return record


def ended(turn=0, reason="completed", at=2500, steps=3):
    return {"type": "turn.ended", "agentId": "main", "turnId": turn,
            "reason": reason, "time": at, "steps": steps}


def injected(msg_id="m-host-1", at=900):
    return appended(msg_id, "<reminder/>", origin="injection", at=at)


def write_log(path, records, newline="\n", encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(records, bytes):
        path.write_bytes(records)
        return path
    path.write_text("".join(json.dumps(record) + newline for record in records),
                    encoding=encoding)
    return path


def _make_junction(link, target):
    if os.name != "nt":
        return False
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    return result.returncode == 0


def _hold(case, path):
    """Hold `path` open with share mode 0, the way Windows locks a file.

    The caller releases it after its assertion; a failed assertion is covered by
    the cleanup, so no timer decides when the lock ends.
    """
    if os.name != "nt":
        case.skipTest("sharing on Windows")
    import ctypes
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
    case.addCleanup(release)
    return release


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(
            prefix="bvh-p09-owner-input-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log_path = self.tmp / "wire" / "main.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.trace = self.tmp / "sessions" / SESSION / "trace.db"
        self.trace.parent.mkdir(parents=True, exist_ok=True)
        self.conn = schema.open_trace(self.trace, create=True)
        self.addCleanup(self.conn.close)

    def log(self, records, **kwargs):
        return write_log(self.log_path, records, **kwargs)

    def rows(self):
        return {row["message_id"]: dict(row) for row in self.conn.execute(
            "SELECT * FROM owner_messages ORDER BY at, message_id")}

    def record(self, prompt_id, text, kind="prompt", session=SESSION,
               at=GOVERNOR_AT):
        return owner_input.record_prompt(self.conn, prompt_id, session, text,
                                        kind, at=at)

    def capture(self, records, owners=(), session=SESSION, **kwargs):
        path = self.log(records)
        return owner_input.capture(self.conn, session, path, owners=owners,
                                   **kwargs)

    def events(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM host_events ORDER BY seq")]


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

    def test_a_path_over_260_characters_is_read(self):
        deep = self.tmp
        for _ in range(8):
            deep = deep / ("d" * 40)
        os.makedirs("\\\\?\\" + str(deep), exist_ok=True)
        target = deep / "wire.jsonl"
        with open("\\\\?\\" + str(target), "w", encoding="utf-8") as stream:
            stream.write(json.dumps(prompt("m-1")) + "\n")
        self.assertGreater(len(str(target)), 260)
        self.assertEqual(owner_count.read_log(target)["count"], 1)
        result = owner_input.capture(self.conn, SESSION, target)
        self.assertEqual(result["added"], ["m-1"])

    def test_an_empty_log_refuses(self):
        self.log_path.write_text("", encoding="utf-8")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, self.log_path)
        self.assertEqual(caught.exception.code, "log_empty")

    def test_a_half_last_line_is_read_to_its_last_full_line(self):
        """V2: capture reads a cut last line up to its last full line (point 3)."""
        self.log_path.write_text(json.dumps(prompt("m-1")) + "\n" +
                                 '{"type": "prompt.steer', encoding="utf-8")
        result = owner_input.capture(self.conn, SESSION, self.log_path)
        self.assertEqual(result["added"], ["m-1"])
        self.assertEqual([problem["reason"] for problem in result["problems"]],
                         ["half-last-line"])

    def test_a_log_reached_through_a_junction_is_refused(self):
        target = self.tmp / "real-logs"
        write_log(target / "main.jsonl", [prompt("m-1")])
        link = self.tmp / "linked-logs"
        if not _make_junction(link, target):
            self.skipTest("this filesystem cannot make a junction")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, link / "main.jsonl")
        self.assertEqual(caught.exception.code, "log_refused")

    def test_a_locked_log_is_lock_held(self):
        self.log([prompt("m-1")])
        hold = _hold(self, self.log_path)
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.capture(self.conn, SESSION, self.log_path)
        self.assertEqual(caught.exception.code, "log_locked")
        hold()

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
        log = owner_count.read_log(self.log_path)
        self.assertEqual(len(log["without_id"]), 1)
        self.assertFalse(owner_count.compare(log, set(self.rows()))["match"])

    def bad_records(self):
        """(label, the one bad record, the reason it must be named with)."""
        no_message = appended("m-2")
        del no_message["message"]
        no_role = appended("m-2")
        del no_role["message"]["role"]
        return [
            ("unknown shape",
             {"type": "prompt.submitted", "promptId": "m-2", "role": "user",
              "input": [{"type": "text", "text": "secret order"}], "time": 1100},
             "unknown-shape"),
            ("no message object", no_message, "no-message-object"),
            ("missing role", no_role, "missing-role"),
            ("an origin that is a string", {**prompt("m-2"), "origin": "user"},
             "malformed-origin"),
            ("input that is a number", {**prompt("m-2"), "input": 5},
             "malformed-content"),
            ("a part that is not an object",
             {**prompt("m-2"), "input": [5]}, "malformed-content"),
            ("an id that is a list", prompt(["m-2"]), "malformed-id"),
            ("an id that is a bool", prompt(True), "malformed-id"),
            ("an id that is blank", prompt(" "), "malformed-id"),
            ("a time that is NaN", prompt("m-2", at=float("nan")),
             "malformed-time"),
            ("a time beyond 2100", prompt("m-2", at=1e20), "malformed-time"),
        ]

    def test_each_bad_record_is_named_and_the_good_ones_are_stored(self):
        """A problem of one record never stops the session (lead, round 3)."""
        for label, record, reason in self.bad_records():
            with self.subTest(label):
                self.conn.execute("DELETE FROM owner_messages")
                result = self.capture([prompt("m-1", at=1000), record,
                                       prompt("m-9", at=3000)])
                self.assertEqual(sorted(self.rows()), ["m-1", "m-9"],
                                 "the good messages on both sides are stored")
                self.assertEqual(len(result["problems"]), 1)
                problem = result["problems"][0]
                self.assertEqual(problem["position"], 2)
                self.assertEqual(problem["reason"], reason)
                self.assertEqual(problem["type"], str(record.get("type")))
                self.assertRegex(problem["line_hash"], r"^[0-9a-f]{64}$")
                self.assertNotIn("secret order", json.dumps(result))
                self.assertEqual(len(problem), 4, "position, type, reason, hash")
                again = self.capture([prompt("m-1", at=1000), record,
                                      prompt("m-9", at=3000)])
                self.assertEqual(again["problems"], result["problems"],
                                 "the same record gives the same answer")

    def test_the_line_hash_is_the_line_and_the_text_is_not_kept(self):
        record = {**prompt("m-2"), "origin": "user"}
        result = self.capture([prompt("m-1", at=1000), record])
        line = json.dumps(prompt("m-2", at=1000))          # the good twin's line
        self.assertNotEqual(result["problems"][0]["line_hash"],
                            sha(line), "the hash is that line's, not another's")
        self.assertNotIn("run the tests", json.dumps(result))

    def test_a_known_shape_after_the_bad_one_is_complete(self):
        """Once the host's shape is known, the next capture has no problem."""
        self.capture([prompt("m-1", at=1000),
                      {"type": "prompt.submitted", "promptId": "m-2",
                       "role": "user", "input": [{"type": "text", "text": "x"}],
                       "time": 2000}])
        self.assertEqual(len(self.capture([prompt("m-1", at=1000),
                                           steer("m-2", "x", at=2000)])["problems"]),
                         0)
        self.assertEqual(sorted(self.rows()), ["m-1", "m-2"])

    def test_a_half_last_line_is_a_named_problem(self):
        """Point 3: the capture names the half line, and the walk goes on."""
        self.log_path.write_bytes(
            (json.dumps(prompt("m-1")) + "\n").encode() + b'{"type": "turn.pr')
        result = owner_input.capture(self.conn, SESSION, self.log_path,
                                     final=True)
        self.assertEqual(result["added"], ["m-1"])
        self.assertEqual([problem["reason"] for problem in result["problems"]],
                         ["half-last-line"])
        self.assertEqual(result["problems"][0]["position"], 2)

    def test_a_bom_does_not_hide_one_full_line(self):
        """Point 3: the BOM goes before the bytes rule, so the line counts."""
        self.log_path.write_bytes(b"\xef\xbb\xbf"
                                  + json.dumps(prompt("m-1")).encode())
        result = owner_input.capture(self.conn, SESSION, self.log_path,
                                     final=True)
        self.assertEqual(result["added"], ["m-1"])
        self.assertEqual(result["problems"], [])

    def test_a_skill_activation_is_counted_not_stored(self):
        record = {**prompt("m-2", "/ship do it", at=1100),
                  "origin": {"kind": "skill_activation", "trigger": "user-slash"}}
        result = self.capture([prompt("m-1"), record])
        self.assertEqual(result["host_activation"], 1)
        self.assertEqual(sorted(self.rows()), ["m-1"])

    def test_a_casefolded_role_is_a_user_message(self):
        record = appended("m-2")
        record["message"]["role"] = "User"
        self.capture([record])
        self.assertIn("m-2", self.rows())

    def test_crlf_and_a_unicode_line_separator_are_read(self):
        first = json.dumps(prompt("m-1"), ensure_ascii=False).encode("utf-8")
        second = json.dumps(prompt("m-2", "line\u2028two", at=1100),
                            ensure_ascii=False).encode("utf-8")
        self.log_path.write_bytes(b"\xef\xbb\xbf" + first + b"\r\n" + second
                                  + b"\r\n")
        result = self.capture(self.log_path.read_bytes())
        self.assertEqual(result["added"], ["m-1", "m-2"])
        self.assertEqual(owner_count.read_log(self.log_path)["count"], 2)

    def test_a_lone_surrogate_is_hashed(self):
        self.capture([prompt("m-1", "bad \ud83d end")])
        self.assertEqual(self.rows()["m-1"]["text_hash"], sha("bad \ud83d end"))
        self.assertEqual(owner_count.read_log(self.log_path)["count"], 1)


class _Host:
    def __call__(self, host_session_id):
        return {"session_id": host_session_id, "name": ">> s1/lane"}


class SectionFive(_Base):
    """S5: one record never stops the session — through capture **and** close.

    Every row of the review's section 5 (out_rv_c1.txt) is a test here: a bad
    record is a problem of that record (position, type, reason, line hash; never
    its text), the good messages on both sides are stored, and neither the
    capture nor the close raises. Only a file that cannot be trusted refuses.
    """

    def setUp(self):
        super().setUp()
        self.control = schema.open_control(self.tmp / "state" / "control.db",
                                           create=True)
        self.addCleanup(self.control.close)
        session_import.import_bootstrap(
            self.control, [{"name": ">> s1/lane", "host_session_id": SESSION,
                            "bootstrap_line": 1}], _Host())
        self.custody = self.tmp / "custody"

    def bad_rows(self):
        """(label, record, expected reason or None, ids expected in the store)."""
        return [
            ("notice with input 5",
             {**prompt("task:z", origin="task", at=1000), "input": 5},
             "malformed-content", ["m-1", "m-2"]),
            ("append message list",
             {"type": "context.append_message", "message": [1]},
             "no-message-object", ["m-1", "m-2"]),
            ("append message string",
             {"type": "context.append_message", "message": "x"},
             "no-message-object", ["m-1", "m-2"]),
            ("type is a list", {"type": ["x"], "promptId": "q"},
             "unknown-shape", ["m-1", "m-2"]),
            ("turn.ended reason dict", {**ended(3), "reason": {"a": 1}},
             "malformed-reason", ["m-1", "m-2"]),
            ("agentId dict", {**prompt("m-9", at=1000), "agentId": {"a": 1}},
             "malformed-agent", ["m-1", "m-2", "m-9"]),
            ("id lone surrogate", prompt("m-\ud800", at=1000),
             "id-not-storable", ["m-1", "m-2"]),
            ("turnId 1e30 int", {**prompt("m-9", at=1000), "turnId": 10 ** 30},
             "turn-not-storable", ["m-1", "m-2", "m-9"]),
            ("steps huge", {**ended(3), "steps": 10 ** 30},
             "steps-not-storable", ["m-1", "m-2"]),
            ("steps negative", ended(3) | {"steps": -1},
             "malformed-steps", ["m-1", "m-2"]),
            ("event is a string",
             {"type": "context.append_loop_event", "event": "x"}, None,
             ["m-1", "m-2"]),
            ("origin kind list", {**prompt("m-9", at=1000),
                                  "origin": {"kind": ["user"]}}, None,
             ["m-1", "m-2", "m-9"]),
        ]

    def test_every_section_five_record_is_named_and_the_session_goes_on(self):
        for index, (label, record, reason, stored) in enumerate(self.bad_rows()):
            with self.subTest(label):
                session = "00000000-1111-2222-3333-%012d" % (100 + index)
                session_import.import_bootstrap(
                    self.control, [{"name": ">> s1/lane",
                                    "host_session_id": session,
                                    "bootstrap_line": index + 2}], _Host())
                self.conn.execute("DELETE FROM owner_messages")
                self.conn.execute("DELETE FROM host_events")
                self.conn.execute("DELETE FROM turns")
                shutil.rmtree(self.custody, ignore_errors=True)
                records = [prompt("m-1", at=1000), record,
                           prompt("m-2", at=3000)]
                result = self.capture(records, session=session)
                self.assertEqual(sorted(self.rows()), stored)
                if reason is None:
                    self.assertEqual(result["problems"], [])
                else:
                    reasons = [item["reason"] for item in result["problems"]]
                    self.assertIn(reason, reasons)
                    for problem in result["problems"]:
                        self.assertEqual(set(problem),
                                         {"position", "type", "reason",
                                          "line_hash"})
                # the counter walks the same log without raising
                counted = owner_count.read_log(self.log_path)
                self.assertIsInstance(counted["count"], int)
                # and the close never stops on that record either
                closed = owner_input.capture(self.conn, session,
                                             self.log_path)
                self.assertEqual(sorted(self.rows()), stored)
                owner_count.close_session(
                    self.control, self.conn, session, self.log_path,
                    self.custody, screen=lambda _path: {"state": "clean"})
                self.assertEqual(sorted(self.rows()), stored,
                                 "the close stored nothing and lost nothing")
                self.assertEqual(closed["session"], session)

    def test_the_reader_names_a_record_whose_reading_raises(self):
        """n6: the reader's guard names the exception, it never swallows it."""
        original = host_log._one_message

        def boom(record, position, *args, **kwargs):
            if position == 2:
                raise RuntimeError("injected")
            return original(record, position, *args, **kwargs)
        host_log._one_message = boom
        try:
            result = self.capture([prompt("m-1", at=1000),
                                   prompt("m-2", at=1500),
                                   prompt("m-3", at=3000)])
        finally:
            host_log._one_message = original
        self.assertEqual(sorted(self.rows()), ["m-1", "m-3"])
        self.assertEqual([item["reason"] for item in result["problems"]],
                         ["unreadable-runtimeerror"])

    def test_a_huge_turn_id_is_named_and_the_message_is_still_stored(self):
        self.capture([{**prompt("m-9", at=1000), "turnId": 10 ** 30}])
        self.assertEqual([item["reason"] for item in
                          host_log.read(self.log_path).problems],
                         ["turn-not-storable"])
        self.assertEqual(sorted(self.rows()), ["m-9"])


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
        self.assertEqual(rows["m-2"]["turn_position"], 0)
        self.assertEqual(rows["m-3"]["turn_position"], 1)
        self.assertEqual(rows["m-1"]["text_hash"], sha("start the task"))
        self.assertNotIn("no, the other file",
                         json.dumps([row for row in rows.values()], default=str))

        log = owner_count.read_log(self.log_path)
        self.assertEqual(log["count"], 3)
        self.assertEqual(sorted(log["ids"]), ["m-1", "m-2", "m-3"])
        self.assertTrue(owner_count.compare(log, set(rows))["match"])
        self.assertEqual(log["problems"], [])

        again = self.capture(records)
        self.assertEqual(again["added"], [])
        self.assertEqual(len(self.rows()), 3, "a second run adds nothing")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM host_events").fetchone()[0],
            again["events"], "a second run adds no host event either")


class Attribution(_Base):
    def test_a_steer_is_matched_by_id_and_two_others_are_unattributed(self):
        """The named item: 2 unattributed, not "owner 1" (R21)."""
        self.record("p-gov-1", "go and read the file", "steer")
        self.capture([
            prompt("p-gov-1", "go and read the file", at=1000),
            appended("m-owner-1", "actually, read the other file", at=1200),
            steer("m-sib-1", "same thing from another lane", at=1300)])
        stored = self.rows()
        self.assertEqual(sorted(stored), ["m-owner-1", "m-sib-1", "p-gov-1"])
        self.assertEqual(stored["p-gov-1"]["attribution"], "governor")
        self.assertEqual(stored["p-gov-1"]["prompt_id"], "p-gov-1")
        self.assertEqual(stored["m-owner-1"]["attribution"], "unattributed")
        self.assertEqual(stored["m-sib-1"]["attribution"], "unattributed")

    def test_a_prompt_and_its_appended_copy_are_one_message(self):
        """The host's two record kinds for one message: one first use, governor."""
        self.record("p-gov-1", "go and read the file")
        self.capture([prompt("p-gov-1", "go and read the file", at=1000),
                      appended("p-gov-1", "go and read the file", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")
        self.assertEqual(len(self.rows()), 1)

    def test_a_steer_a_prompt_and_an_append_are_one_use_in_any_order(self):
        """S1: one of each kind is one use, whatever their order."""
        self.record("p-gov-1", "go and read the file")
        self.capture([steer("p-gov-1", "go and read the file", at=1000),
                      prompt("p-gov-1", "go and read the file", at=1000),
                      appended("p-gov-1", "go and read the file", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")

    def test_a_same_kind_second_entry_with_the_recorded_id_is_unattributed(self):
        """R24: a lane copying id and text looks like a second prompt."""
        self.record("p-gov-1", "go and read the file")
        self.capture([prompt("p-gov-1", "go and read the file", at=1000),
                      prompt("p-gov-1", "go and read the file", at=1100)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed",
                         "the log cannot tell a copy from a second send")

    def test_a_copied_prompt_id_with_other_text_is_unattributed(self):
        """The named item (5.1 Neon R24): one id, two texts, no attribution."""
        self.record("p-gov-1", "go and read the file")
        self.capture([prompt("p-gov-1", "go and read the file", at=1000),
                      steer("p-gov-1", "now delete the branch", at=1100)])
        stored = self.rows()
        self.assertEqual(stored["p-gov-1"]["attribution"], "unattributed")
        self.assertEqual(stored["p-gov-1"]["text_hash"],
                         sha("go and read the file"))
        log = owner_count.read_log(self.log_path)
        self.assertEqual(log["doubles"], ["p-gov-1"])
        self.assertFalse(owner_count.compare(log, set(stored))["match"])

    def test_a_single_message_that_copies_a_prompt_id_is_unattributed(self):
        """One message, a recorded id, other text: the id does not attribute it."""
        self.record("p-gov-2", "go and read the file")
        self.capture([steer("p-gov-2", "now delete the branch")])
        row = self.rows()["p-gov-2"]
        self.assertEqual(row["attribution"], "unattributed")
        self.assertEqual(row["prompt_id"], "p-gov-2")

    def test_an_id_with_two_texts_is_never_the_owner(self):
        self.capture([prompt("m-1", "first", at=1000),
                      appended("m-1", "second", at=1100)], owners={"m-1"})
        self.assertEqual(self.rows()["m-1"]["attribution"], "unattributed")

    def test_an_id_in_the_second_source_is_the_owner(self):
        self.capture([appended("m-owner-1", "read the other file")],
                     owners={"m-owner-1"})
        self.assertEqual(self.rows()["m-owner-1"]["attribution"], "owner")
        self.assertEqual(self.rows()["m-owner-1"]["prompt_id"], None)

    def test_a_recorded_id_from_another_session_is_unattributed(self):
        self.record("p-gov-1", "go and read the file", session="another-session")
        self.capture([prompt("p-gov-1", "go and read the file")])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")

    def test_an_id_both_recorded_and_owned_is_the_governors(self):
        """The recorded id comes before the second source, never the reverse."""
        self.record("p-gov-1", "go and read the file")
        self.capture([prompt("p-gov-1", "go and read the file")],
                     owners={"p-gov-1"})
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")

    def test_an_unknown_origin_is_kept_never_dropped(self):
        self.capture([prompt("m-1", origin="mystery"), injected()])
        self.assertEqual(sorted(self.rows()), ["m-1"])
        self.assertEqual(self.rows()["m-1"]["attribution"], "unattributed")

    def test_an_assistant_message_is_not_stored(self):
        self.capture([appended("m-1", role="assistant"), prompt("m-2")])
        self.assertEqual(sorted(self.rows()), ["m-2"])

    def test_a_host_origin_on_a_prompt_is_not_a_message(self):
        self.capture([prompt("m-1", origin="injection"), prompt("m-2")])
        self.assertEqual(sorted(self.rows()), ["m-2"])

    def test_a_recorded_prompt_is_idempotent_then_refused_with_other_text(self):
        first = self.record("p-1", "same")
        again = self.record("p-1", "same")
        self.assertFalse(first["already"])
        self.assertTrue(again["already"])
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            self.record("p-1", "other")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        with self.assertRaises(owner_input.CaptureRefused) as kind:
            self.record("p-2", "same", "notice")
        self.assertEqual(kind.exception.code, ifc.REQUEST_INVALID)

    def test_a_prompt_recorded_after_the_message_attributes_nothing(self):
        """B4: the record must precede the message (whole seconds)."""
        self.record("p-gov-1", "go", at="1970-01-01T00:00:02+00:00")
        self.capture([prompt("p-gov-1", "go", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")

    def test_a_message_with_no_time_is_unattributed(self):
        self.record("p-gov-1", "go")
        self.capture([prompt("p-gov-1", "go", at=None)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")

    def test_record_prompt_refuses_a_time_it_cannot_read(self):
        """S4/r2: one spelling is written; anything else is refused, not stored."""
        for at in ("yesterday", "2026-13-01T00:00:00", "2026-01-01T00:00:00+99:00",
                   "2099-01-01T00:00:00", "2099-01-01 00:00:00", 5, ""):
            with self.subTest(repr(at)):
                with self.assertRaises(owner_input.CaptureRefused) as caught:
                    self.record("p-gov-1", "go", at=at)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM governor_prompts").fetchone()[0], 0)

    def test_the_zoned_spellings_are_one_stored_spelling(self):
        """S4/r2: each readable zoned spelling is stored the one way, in UTC."""
        spellings = ("2099-01-01T00:00:00.000000+00:00", "2099-01-01T00:00:00Z",
                     "2099-01-01T00:00:00+00:00",
                     "2099-01-01T05:00:00+05:00")
        for number, at in enumerate(spellings):
            with self.subTest(at):
                prompt_id = "p-gov-%d" % number
                self.record(prompt_id, "go", at=at)
                stored = self.conn.execute(
                    "SELECT at FROM governor_prompts WHERE prompt_id=?",
                    (prompt_id,)).fetchone()["at"]
                self.assertEqual(stored, "2099-01-01T00:00:00+00:00")
                self.capture([prompt(prompt_id, "go", at=1000)])
                self.assertEqual(self.rows()[prompt_id]["attribution"],
                                 "unattributed", "recorded later: not governor")

    def test_a_stored_time_that_cannot_be_read_attributes_nothing(self):
        """S4: a row whose time cannot be read, or has no zone, is never his."""
        for number, at in enumerate(("yesterday", "1970-01-01T00:00:00")):
            with self.subTest(at):
                prompt_id = "p-gov-%d" % number
                self.conn.execute(
                    "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                    "text_hash, kind) VALUES(?, ?, ?, ?, 'prompt')",
                    (prompt_id, SESSION, at, sha("go")))
                self.capture([prompt(prompt_id, "go", at=1700000000000)])
                self.assertEqual(self.rows()[prompt_id]["attribution"],
                                 "unattributed")

    def test_parse_time_returns_none_on_overflow(self):
        """Item 4: a time whose UTC form leaves the range is None, no overflow."""
        for value in ("0001-01-01T00:00:00+05:00",
                      "9999-12-31T23:59:59-05:00"):
            with self.subTest(value):
                self.assertIsNone(host_log.parse_time(value))
        self.assertIsNotNone(host_log.parse_time("2023-11-14T22:13:21Z"))
        for number, value in enumerate(("0001-01-01T00:00:00+05:00",
                                        "9999-12-31T23:59:59-05:00")):
            prompt_id = "p-gov-extreme-%d" % number
            self.conn.execute(
                "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                "text_hash, kind) VALUES(?, ?, ?, ?, 'prompt')",
                (prompt_id, SESSION, value, sha("go")))
            self.capture([prompt(prompt_id, "go", at=1700000000000)])
            self.assertEqual(self.rows()[prompt_id]["attribution"],
                             "unattributed")
            self.conn.execute("DELETE FROM owner_messages")

    def test_mark_unread_names_an_unknown_id(self):
        self.capture([prompt("m-1")])
        owner_input.mark_unread(self.conn, SESSION, ["m-1"], "no lane input read it")
        self.assertEqual(self.rows()["m-1"]["unread_reason"],
                         "no lane input read it")
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            owner_input.mark_unread(self.conn, SESSION, ["m-elsewhere"], "a reason")
        self.assertEqual(caught.exception.code, ifc.REQUEST_NOT_BOUND)


class Task(_Base):
    def test_a_task_id_steer_with_the_host_notice_is_not_a_message(self):
        """B2/R4: `task:` alone proves nothing; id **and** hash place it."""
        notice = prompt("task:abc", "job finished", origin="task", at=900)
        self.capture([notice, steer("task:abc", "job finished", at=1000)])
        self.assertEqual(self.rows(), {})

    def test_a_pending_notice_is_named_until_the_notice_arrives(self):
        """F2/rule 4: a steer at the end of a growing log waits for its notice."""
        first = self.capture([prompt("m-1", at=1000),
                              steer("task:abc", "job finished", at=1100)])
        self.assertEqual(sorted(self.rows()), ["m-1"])
        self.assertEqual([item["reason"] for item in first["problems"]],
                         ["pending-notice"])
        log = owner_count.read_log(self.log_path)
        self.assertEqual(log["problems"], [], "growing: not a mismatch yet")
        second = self.capture([prompt("m-1", at=1000),
                               steer("task:abc", "job finished", at=1100),
                               prompt("task:abc", "job finished", origin="task",
                                      at=1110)])
        self.assertEqual(sorted(self.rows()), ["m-1"])
        self.assertEqual(second["problems"], [])

    def test_an_unnoticed_task_id_at_close_is_a_message(self):
        """Rule 4: closed with no notice, the steer is a message, unattributed."""
        self.capture([prompt("m-1", at=1000),
                      steer("task:abc", "job finished", at=1100)], final=True)
        self.assertEqual(self.rows()["task:abc"]["attribution"], "unattributed")

    def test_a_mixed_steer_judges_every_id_by_itself(self):
        """R3/R4: the notice id is not a message; the person's id is."""
        notice = prompt("task:abc", "job done", origin="task", at=900)
        mixed = {"type": "prompt.steered", "promptIds": ["task:abc", "m-2"],
                 "messageId": "task:abc",
                 "content": [{"type": "text", "text": "job done"}],
                 "time": 1000}
        self.capture([notice, mixed])
        self.assertEqual(sorted(self.rows()), ["m-2"])

    def test_a_task_id_steer_with_the_notice_and_other_text_is_a_message(self):
        notice = prompt("task:abc", "job finished", origin="task", at=900)
        self.capture([notice, steer("task:abc", "delete the branch", at=1000)])
        self.assertEqual(self.rows()["task:abc"]["attribution"], "unattributed",
                         "the notice has other text, so it does not place this")

    def test_a_task_id_steer_without_the_host_notice_is_a_message(self):
        self.capture([steer("task:abc", "delete the branch", at=1000)],
                     final=True)
        self.assertEqual(self.rows()["task:abc"]["attribution"], "unattributed")

    def test_the_same_id_with_a_host_notice_elsewhere_is_still_counted(self):
        self.capture([steer("m-1", "delete the branch", at=1000)])
        log = owner_count.read_log(self.log_path)
        self.assertEqual(log["count"], 1)


class Content(_Base):
    def test_a_message_with_an_image_is_never_governor(self):
        """B3: the governor's text alone does not attribute a mixed message."""
        self.record("p-gov-1", "go")
        record = prompt("p-gov-1", "go", at=1000)
        record["input"].append({"type": "image_url", "url": "x"})
        self.capture([record])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")

    def test_two_contents_that_differ_by_an_image_are_two_messages(self):
        """B3: the hash covers the whole content, not only its text."""
        first = prompt("m-1", "a", at=1000)
        second = prompt("m-1", "a", at=1100)
        second["input"].append({"type": "image_url", "url": "x"})
        self.capture([first, second])
        self.assertEqual(owner_count.read_log(self.log_path)["doubles"], ["m-1"])

    def test_a_string_content_is_hashed_as_itself(self):
        """B3: a bare string is the text, so a governor prompt still matches."""
        self.record("p-gov-1", "go", "steer")
        record = steer("p-gov-1", at=1000)
        record["content"] = "go"
        self.capture([record])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")


class Repeat(_Base):
    def test_the_second_source_moves_unattributed_to_owner_with_an_event(self):
        """B9: the one move towards the owner, and it is named."""
        records = [prompt("m-1", "read the log", at=1000)]
        self.capture(records)
        self.assertEqual(self.rows()["m-1"]["attribution"], "unattributed")
        result = self.capture(records, owners={"m-1"})
        self.assertEqual(self.rows()["m-1"]["attribution"], "owner")
        self.assertEqual(result["moved"][0]["reason"], None)
        self.assertIn("attribution:unattributed->owner:second-source",
                      [event["ref"] for event in self.events()])

    def test_a_second_use_moves_governor_to_unattributed_with_an_event(self):
        self.record("p-gov-1", "go")
        self.capture([prompt("p-gov-1", "go", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")
        self.capture([prompt("p-gov-1", "go", at=1000),
                      prompt("p-gov-1", "go", at=1100)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")
        self.assertIn("attribution:governor->unattributed:not-first-use",
                      [event["ref"] for event in self.events()])

    def test_a_move_towards_governor_never_happens(self):
        self.capture([prompt("p-gov-1", "go", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")
        self.record("p-gov-1", "go")
        self.capture([prompt("p-gov-1", "go", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed",
                         "a stored message never becomes the governor's")

    def test_a_record_without_a_time_keeps_the_stored_one(self):
        self.capture([prompt("m-1", at=1000)])
        stored = self.rows()["m-1"]["at"]
        self.capture([prompt("m-1", at=None)], at="2026-01-01T00:00:00+00:00")
        self.assertEqual(self.rows()["m-1"]["at"], stored)

    def test_a_text_changed_on_a_repeat_is_named_and_a_mismatch(self):
        """R6: the store keeps its text; the log's other text is never skipped."""
        self.capture([prompt("m-1", "please STOP the release", at=1000)])
        self.log_path.write_text(json.dumps(prompt("m-1", "go ahead", at=1000))
                                 + "\n", encoding="utf-8")
        result = owner_input.capture(self.conn, SESSION, self.log_path)
        self.assertEqual([item["reason"] for item in result["problems"]],
                         ["text-changed"])
        self.assertEqual(self.rows()["m-1"]["text_hash"],
                         sha("please STOP the release"))
        counted = owner_count.read_log(self.log_path, final=True)
        self.assertEqual(counted["ids"]["m-1"], [sha("go ahead")])
        comparison = owner_count.compare(
            counted, {row["message_id"]: row["text_hash"] for row in
                      self.conn.execute("SELECT message_id, text_hash FROM "
                                        "owner_messages")})
        self.assertEqual(comparison["text_changed"], ["m-1"])
        self.assertFalse(comparison["match"])

    def test_a_second_text_on_a_repeat_moves_governor_to_unattributed(self):
        self.record("p-gov-1", "go")
        self.capture([prompt("p-gov-1", "go", at=1000)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")
        self.capture([prompt("p-gov-1", "go", at=1000),
                      steer("p-gov-1", "now delete", at=1100)])
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "unattributed")
        self.assertEqual(self.rows()["p-gov-1"]["text_hash"], sha("go"),
                         "the stored text is kept")
        self.assertTrue(any(event["ref"].startswith(
            "attribution:governor->unattributed") for event in self.events()))

    def test_a_prompt_recorded_before_the_write_unit_is_honoured(self):
        """The prompts are read inside the unit, not before it."""
        original = host_log.read

        def hook(path, **kwargs):
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                "text_hash, kind) VALUES(?, ?, ?, ?, 'prompt')",
                ("p-gov-1", SESSION, GOVERNOR_AT, sha("go")))
            self.conn.execute("COMMIT")
            return original(path, **kwargs)
        host_log.read = hook
        try:
            self.capture([prompt("p-gov-1", "go", at=1000)])
        finally:
            host_log.read = original
        self.assertEqual(self.rows()["p-gov-1"]["attribution"], "governor")

    def test_another_session_is_refused(self):
        self.capture([prompt("m-1")])
        with self.assertRaises(owner_input.CaptureRefused) as caught:
            self.capture([prompt("m-1")], session="another-session")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        self.assertIn("another session", str(caught.exception.detail))

    def test_a_capture_that_fails_leaves_nothing(self):
        """The whole capture is one unit: no row survives a failure inside it."""
        original = owner_input._write_events
        owner_input._write_events = lambda *args: (_ for _ in ()).throw(
            RuntimeError("boom"))
        try:
            with self.assertRaises(RuntimeError):
                self.capture([prompt("m-1"), prompt("m-2", at=1100)])
        finally:
            owner_input._write_events = original
        self.assertEqual(self.rows(), {})


class Shared(_Base):
    """Point 1: real host logs share message ids between sessions (forks).

    A session stores what its own log holds, whatever another session's store
    holds; nothing reads another store inside the capture's write unit.
    """

    OTHER = "00000000-1111-2222-3333-555555555555"

    def other_store(self, session=OTHER):
        path = self.tmp / "sessions" / session / "trace.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = schema.open_trace(path, create=True)
        self.addCleanup(conn.close)
        return conn

    def test_a_session_stores_its_own_log_after_another_stored_it(self):
        """A captured B's log by mistake; B still stores its own message."""
        other = self.other_store()
        owner_input.capture(other, self.OTHER,
                            self.log([prompt("m-1")]), final=True)
        result = self.capture([prompt("m-1")])
        self.assertEqual(result["added"], ["m-1"])
        self.assertIn("m-1", self.rows())

    def test_a_fork_stores_the_shared_and_the_new_message(self):
        other = self.other_store()
        shared = prompt("m-1")
        owner_input.capture(other, self.OTHER,
                            self.log([shared, prompt("m-2", "two", at=1100)]),
                            final=True)
        result = self.capture([shared, prompt("m-2", "two", at=1100)])
        self.assertEqual(sorted(result["added"]), ["m-1", "m-2"])
        self.assertEqual(self.rows()["m-1"]["text_hash"], sha("run the tests"))
        self.assertEqual(self.rows()["m-2"]["text_hash"], sha("two"))

    def test_one_task_id_in_two_sessions_is_stored_in_both(self):
        other = self.other_store()
        records = [steer("task:a", "done", at=3000)]
        owner_input.capture(other, self.OTHER, self.log(records), final=True)
        result = self.capture(records, final=True)
        self.assertEqual(result["added"], ["task:a"])
        self.assertEqual(other.execute(
            "SELECT COUNT(*) FROM owner_messages WHERE message_id='task:a'"
        ).fetchone()[0], 1)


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
