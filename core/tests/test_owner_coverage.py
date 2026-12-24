#!/usr/bin/env python3
"""The LED-6 owner-message coverage check (plan 4.3 S11-inc R8).

Every case the round-2 review reproduced is a test here: the same id with other
text, no id, no origin, an unknown origin, a governor id with other text, a
session in the record with no log, a truncated or non-UTF-8 log, a lane input
that claims an id the log does not hold. The pass is INCOMPLETE while any user
message is unattributed, uncovered or uncaptured.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))

import owner_coverage  # noqa: E402

SESSION = "00000000-1111-2222-3333-444444444444"


def message(msg_id, text="do the thing", origin="user", role="user", at=1000):
    record = {"type": "context.append_message", "agentId": "main",
              "message": {"role": role, "content": [{"type": "text", "text": text}],
                          "id": msg_id},
              "time": at}
    if origin is not None:
        record["message"]["origin"] = {"kind": origin}
    if msg_id is None:
        record["message"].pop("id")
    return record


def prompt(msg_id, text="do the thing", origin="user", at=1000):
    record = {"type": "turn.prompt", "agentId": "main",
              "input": [{"type": "text", "text": text}], "origin": {"kind": origin},
              "turnId": 0, "time": at}
    if msg_id is not None:
        record["promptId"] = msg_id
    return record


def steered(msg_id, text="do the thing", at=1000):
    return {"type": "prompt.steered", "agentId": "main",
            "messageId": msg_id, "promptIds": [msg_id],
            "content": [{"type": "text", "text": text}], "time": at}


def injection(msg_id, at=1000):
    return message(msg_id, text="<system-reminder>date</system-reminder>",
                   origin="injection", at=at)


def write_log(path, records, encoding="utf-8"):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n",
                    encoding=encoding)
    return path


class _Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-led6-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self, records, name="wire.jsonl"):
        return write_log(self.tmp / name, records)

    def record(self, **overrides):
        governor = overrides.pop("governor_prompts", [])
        session = {"session": SESSION,
                   "captured_ids": ["msg_1", "msg_2", "msg_3"],
                   "covered_ids": ["msg_1", "msg_2", "msg_3"],
                   "unread": []}
        session.update(overrides)
        return {"schema_version": 1, "sessions": [session],
                "governor_prompts": governor}

    def check(self, records, record=None, **overrides):
        return owner_coverage.check(
            {"log": str(self.log(records)), "session": SESSION},
            record or self.record(**overrides))


class Count(_Temp):
    def test_the_count_is_the_logs_own_role_count(self):
        report = self.check([prompt("msg_1"), message("msg_1"),
                             injection("msg_x"), message("msg_2", at=2000)])
        self.assertEqual(report.total, 2)
        self.assertEqual(report.owner_ids, ["msg_1", "msg_2"])

    def test_a_prompt_and_its_appended_message_count_once(self):
        report = self.check([prompt("msg_1"), message("msg_1")],
                            captured_ids=["msg_1"], covered_ids=["msg_1"])
        self.assertEqual(report.total, 1)
        self.assertTrue(report.coverage_complete, report.summary())
        self.assertEqual(len(report.unattributed), 1, "R21: not the owner's by id")
        self.assertFalse(report.complete)

    def test_a_host_injection_is_not_owner_input(self):
        report = self.check([injection("msg_x"), prompt("msg_1")],
                            captured_ids=["msg_1"], covered_ids=["msg_1"])
        self.assertEqual(report.total, 1)
        self.assertEqual(report.owner_ids, ["msg_1"])
        self.assertEqual([item["id"] for item in report.unattributed], ["msg_1"],
                         "the injection is absent; the owner message is listed")

    def test_the_same_id_with_other_text_is_unattributed(self):
        report = self.check([prompt("msg_1", text="first", at=1),
                             prompt("msg_1", text="SECOND other", at=5)],
                            captured_ids=["msg_1"], covered_ids=["msg_1"])
        self.assertEqual(report.total, 0)
        self.assertTrue(report.unattributed)
        self.assertIn("more than one text", report.unattributed[0]["reason"])
        self.assertFalse(report.complete)
        self.assertIn("unattributed", report.summary())

    def test_a_user_message_with_no_id_is_unattributed(self):
        report = self.check([prompt("msg_1"), prompt(None, text="steer", at=5)],
                            captured_ids=["msg_1"], covered_ids=["msg_1"])
        self.assertIn("no id", " ".join(item["reason"]
                                        for item in report.unattributed))
        self.assertFalse(report.complete)

    def test_a_user_message_with_no_origin_is_unattributed(self):
        report = self.check([prompt("msg_1"),
                             message("msg_2", text="steer", origin=None, at=5)],
                            captured_ids=["msg_1", "msg_2"],
                            covered_ids=["msg_1", "msg_2"])
        self.assertIn("msg_2", [item["id"] for item in report.unattributed])
        self.assertFalse(report.complete)

    def test_a_user_message_with_an_unknown_origin_is_unattributed(self):
        report = self.check([prompt("msg_1"),
                             message("msg_2", origin="alias", at=5)],
                            captured_ids=["msg_1", "msg_2"],
                            covered_ids=["msg_1", "msg_2"])
        self.assertIn("msg_2", [item["id"] for item in report.unattributed])

    def test_a_governor_prompt_is_not_owner_input(self):
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = self.check([prompt("msg_1"), prompt("msg_g", text="lane, continue")],
                            captured_ids=["msg_1"], covered_ids=["msg_1"],
                            governor_prompts=[{"id": "msg_g",
                                               "text_sha256": digest,
                                               "session": SESSION,
                                               "at": "1970-01-01T00:00:00+00:00"}])
        self.assertEqual(report.total, 1)
        self.assertEqual(report.governor, ["msg_g"])
        self.assertTrue(report.coverage_complete, report.summary())
        self.assertFalse(report.complete, "the owner message has no recorded id")

    def test_a_message_with_no_time_is_not_the_governors(self):
        """B4 in the coverage: the recorded prompt must not be later than it."""
        import hashlib
        digest = hashlib.sha256(b"go").hexdigest()
        record = prompt("msg_1", "go")
        del record["time"]
        report = self.check([record, prompt("msg_2", at=2000)],
                            captured_ids=["msg_1", "msg_2"],
                            covered_ids=["msg_1", "msg_2"],
                            governor_prompts=[{"id": "msg_1",
                                               "text_sha256": digest,
                                               "session": SESSION,
                                               "at": "1970-01-01T00:00:00+00:00"}])
        self.assertEqual(report.governor, [])
        self.assertIn("no time",
                      " ".join(item["reason"] for item in report.unattributed))

    def test_a_stored_time_that_cannot_be_read_attributes_nothing(self):
        """S4/m6 in the coverage: an unreadable or zone-less time is not his."""
        import hashlib
        digest = hashlib.sha256(b"go").hexdigest()
        for at in ("yesterday", "1970-01-01T00:00:00"):
            with self.subTest(at):
                report = self.check([prompt("msg_1", "go", at=1700000000000)],
                                    captured_ids=["msg_1"],
                                    covered_ids=["msg_1"],
                                    governor_prompts=[{
                                        "id": "msg_1",
                                        "text_sha256": digest,
                                        "session": SESSION, "at": at}])
                self.assertEqual(report.governor, [])
                self.assertIn("no time", " ".join(
                    item["reason"] for item in report.unattributed))

    def test_a_prompt_of_another_session_attributes_nothing_here(self):
        """B5: coverage reads this session's prompts only."""
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = self.check([prompt("msg_1"), prompt("msg_g", text="lane, continue")],
                            captured_ids=["msg_1", "msg_g"],
                            covered_ids=["msg_1", "msg_g"],
                            governor_prompts=[{"id": "msg_g",
                                               "text_sha256": digest,
                                               "session": "another-session",
                                               "at": "1970-01-01T00:00:00+00:00"}])
        self.assertEqual(report.governor, [])
        self.assertIn("msg_g", report.owner_ids,
                      "another session's prompt is nobody's here")

    def test_a_prompt_recorded_after_the_message_attributes_nothing(self):
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = self.check([prompt("msg_1"),
                             prompt("msg_g", text="lane, continue", at=1000)],
                            captured_ids=["msg_1", "msg_g"],
                            covered_ids=["msg_1", "msg_g"],
                            governor_prompts=[{"id": "msg_g",
                                               "text_sha256": digest,
                                               "session": SESSION,
                                               "at": "1970-01-01T00:00:02+00:00"}])
        self.assertEqual(report.governor, [])
        self.assertIn("recorded after the message",
                      " ".join(item["reason"] for item in report.unattributed))

    def test_a_copied_prompt_id_with_other_text_is_unattributed(self):
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = self.check([prompt("msg_1"), prompt("msg_g", text="something else")],
                            captured_ids=["msg_1"], covered_ids=["msg_1"],
                            governor_prompts=[{"id": "msg_g",
                                               "text_sha256": digest,
                                               "session": SESSION,
                                               "at": "1970-01-01T00:00:00+00:00"}])
        self.assertIn("recorded prompt id with other text",
                      " ".join(item["reason"] for item in report.unattributed))
        self.assertFalse(report.complete)

    def test_a_governor_prompt_with_no_recorded_hash_is_unattributed(self):
        report = self.check([prompt("msg_1"), prompt("msg_g")],
                            captured_ids=["msg_1"], covered_ids=["msg_1"],
                            governor_prompts=[{"id": "msg_g"}])
        self.assertTrue(report.unattributed)
        self.assertFalse(report.complete)


    def test_a_governor_id_used_twice_is_unattributed(self):
        """S1: one of each kind is one use; a second record is a second use."""
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = self.check(
            [prompt("msg_g", text="lane, continue"),
             prompt("msg_g", text="lane, continue", at=1001)],
            captured_ids=["msg_g"], covered_ids=["msg_g"],
            governor_prompts=[{"id": "msg_g", "text_sha256": digest,
                               "session": SESSION,
                               "at": "1970-01-01T00:00:00+00:00"}])
        self.assertEqual(report.governor, [], "a second use is not the governor's")
        self.assertIn("msg_g", [item["id"] for item in report.unattributed])
        self.assertFalse(report.complete)

    def test_a_steer_a_prompt_and_an_append_are_one_use(self):
        """S1: the three kinds of one message are one use, in any order."""
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = self.check(
            [steered("msg_g", text="lane, continue"),
             prompt("msg_g", text="lane, continue", at=1000),
             message("msg_g", text="lane, continue", at=1000)],
            captured_ids=["msg_g"], covered_ids=["msg_g"],
            governor_prompts=[{"id": "msg_g", "text_sha256": digest,
                               "session": SESSION,
                               "at": "1970-01-01T00:00:00+00:00"}])
        self.assertEqual(report.governor, ["msg_g"])
        self.assertEqual(report.total, 0)
        self.assertTrue(report.complete, report.summary())

    def test_a_problem_makes_the_coverage_incomplete(self):
        """S6: a record the reader could not place is printed and not complete."""
        bad = {"type": "new.input", "role": "user", "promptId": "m-7",
               "content": [{"type": "text", "text": "stop"}], "time": 1500}
        report = self.check([prompt("msg_1", at=1000), bad],
                            captured_ids=["msg_1"], covered_ids=["msg_1"])
        self.assertEqual([item["reason"] for item in report.problems],
                         ["unknown-shape"])
        self.assertFalse(report.coverage_complete)
        self.assertIn("unknown-shape", report.summary())
        self.assertNotIn("stop", report.summary(), "never the record's text")

    def test_a_log_with_no_owner_message_says_there_was_nothing_to_attribute(self):
        report = self.check([injection("msg_x")])
        text = report.summary()
        self.assertIn("nothing to attribute", text)
        self.assertNotIn("attribution attributed", text)


class Refusals(_Temp):
    def test_a_record_path_that_is_not_there_is_record_missing(self):
        spec = {"log": str(self.log([prompt("msg_1")])), "session": SESSION}
        with self.assertRaises(owner_coverage.CoverageRefused) as caught:
            owner_coverage.check(spec, str(self.tmp / "absent.json"))
        self.assertEqual(caught.exception.code, "record_missing")

    def test_a_spec_without_a_log_is_spec_invalid(self):
        with self.assertRaises(owner_coverage.CoverageRefused) as caught:
            owner_coverage.check({"session": SESSION}, self.record())
        self.assertEqual(caught.exception.code, "spec_invalid")


class Coverage(_Temp):
    def test_every_uncovered_message_is_listed(self):
        report = self.check([prompt("msg_1"), prompt("msg_2", at=2000)],
                            captured_ids=["msg_1", "msg_2"],
                            covered_ids=["msg_1"])
        self.assertEqual([m["id"] for m in report.uncovered], ["msg_2"])
        self.assertFalse(report.complete)
        self.assertFalse(report.coverage_complete)

    def test_a_message_the_capture_missed_is_reported_and_blocks_the_pass(self):
        report = self.check([prompt("msg_1"), prompt("msg_2", at=2000)],
                            captured_ids=["msg_1"], covered_ids=["msg_1"])
        self.assertEqual([m["id"] for m in report.not_captured], ["msg_2"])
        self.assertFalse(report.coverage_complete)

    def test_an_undumped_window_is_reported(self):
        events = [prompt("msg_1", at=1000), prompt("msg_2", at=2000)]
        events += [prompt("msg_%d" % n, at=10_000 + n) for n in range(3, 8)]
        report = self.check(events, captured_ids=["msg_1", "msg_2"],
                            covered_ids=["msg_1", "msg_2"])
        self.assertEqual(len(report.windows), 1)
        window = report.windows[0]
        self.assertEqual(window["count"], 5)
        self.assertEqual((window["start_ms"], window["end_ms"]), (10_003, 10_007))

    def test_an_isolated_uncovered_message_is_still_reported(self):
        report = self.check([prompt("m%d" % n, at=n) for n in range(5)],
                            captured_ids=["m%d" % n for n in range(5)],
                            covered_ids=["m1", "m2", "m3"])
        self.assertEqual([window["count"] for window in report.windows], [1, 1])

    def test_a_covered_session_is_still_not_attributed(self):
        report = self.check([prompt("msg_1")], captured_ids=["msg_1"],
                            covered_ids=["msg_1"])
        self.assertTrue(report.coverage_complete)
        self.assertFalse(report.complete)
        self.assertIn("no recorded prompt id", report.unattributed[0]["reason"])
        self.assertIn("attribution unattributed", report.summary())

    def test_an_unread_message_with_a_reason_is_listed_not_uncovered(self):
        report = self.check([prompt("msg_1"), prompt("msg_2", at=2000)],
                            captured_ids=["msg_1", "msg_2"], covered_ids=["msg_1"],
                            unread=[{"id": "msg_2", "reason": "out of scope"}])
        self.assertEqual(report.uncovered, [])
        self.assertEqual([m["id"] for m in report.unread], ["msg_2"])
        self.assertTrue(report.coverage_complete, report.summary())

    def test_an_unread_entry_without_a_reason_is_not_complete(self):
        report = self.check([prompt("msg_1")], captured_ids=["msg_1"],
                            covered_ids=[], unread=[{"id": "msg_1", "reason": ""}])
        self.assertFalse(report.complete)

    def test_a_covered_id_the_log_does_not_hold_is_reported(self):
        report = self.check([prompt("msg_1")], captured_ids=["msg_1"],
                            covered_ids=["msg_1", "msg_x"])
        self.assertEqual(report.unknown_coverage, ["msg_x"])

    def test_a_record_for_another_session_is_reported(self):
        report = owner_coverage.check(
            {"log": str(self.log([prompt("msg_1")])), "session": SESSION},
            {"schema_version": 1, "sessions": [{"session": "another",
                                                "captured_ids": [],
                                                "covered_ids": [], "unread": []}]})
        self.assertIn("another", report.missing_sessions)
        self.assertFalse(report.complete)
        self.assertFalse(report.coverage_complete)

    def test_a_session_in_the_record_with_no_log_is_incomplete(self):
        record = self.record()
        record["sessions"].append({"session": "T", "captured_ids": [],
                                   "covered_ids": [], "unread": []})
        result = owner_coverage.check_all(
            [{"log": str(self.log([prompt("msg_1")])), "session": SESSION}],
            record)
        self.assertFalse(result["complete"])
        self.assertEqual(result["unmatched_sessions"], ["T"])

    def test_a_record_with_two_entries_for_one_session_refuses(self):
        record = self.record()
        record["sessions"].append(dict(record["sessions"][0]))
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            self.check([prompt("msg_1")], record=record)
        self.assertEqual(ctx.exception.code, "record_invalid")


class Inputs(_Temp):
    def test_a_locked_log_is_lock_held(self):
        path = self.log([prompt("m-1")])
        if os.name != "nt":
            self.skipTest("sharing on Windows")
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
        self.assertNotIn(handle, (None, ctypes.c_void_p(-1).value))
        state = {"closed": False}

        def release():
            if not state["closed"]:
                state["closed"] = True
                kernel32.CloseHandle(handle)
        timer = threading.Timer(0.4, release)
        timer.start()
        self.addCleanup(timer.join, 5)
        self.addCleanup(release)
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(path), "session": SESSION},
                                 self.record())
        release()
        self.assertEqual(ctx.exception.code, "log_locked")

    def test_a_missing_log_refuses(self):
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(self.tmp / "absent.jsonl"),
                                  "session": SESSION}, self.record())
        self.assertEqual(ctx.exception.code, "log_missing")

    def test_an_empty_log_refuses(self):
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(self.log([])), "session": SESSION},
                                 self.record())
        self.assertEqual(ctx.exception.code, "log_empty")

    def test_a_log_with_no_owner_message_is_incomplete_not_a_pass(self):
        report = self.check([injection("msg_x")])
        self.assertEqual(report.total, 0)
        self.assertFalse(report.complete)

    def test_a_pending_notice_is_a_message_in_the_coverage(self):
        """R5: the coverage reads the final copy; a steer with no notice counts."""
        record = {"type": "prompt.steered", "messageId": "task:a",
                  "promptIds": ["task:a"],
                  "content": [{"type": "text", "text": "done"}], "time": 1500}
        report = self.check([prompt("msg_1", at=1000), record],
                            captured_ids=["msg_1", "task:a"],
                            covered_ids=["msg_1", "task:a"])
        self.assertIn("task:a", report.owner_ids)

    def test_an_unreadable_record_refuses(self):
        bad = self.tmp / "record.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(self.log([prompt("msg_1")])),
                                  "session": SESSION}, str(bad))
        self.assertEqual(ctx.exception.code, "record_unreadable")

    def test_a_record_of_the_wrong_shape_refuses(self):
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(self.log([prompt("msg_1")])),
                                  "session": SESSION}, {"sessions": "not a list"})
        self.assertEqual(ctx.exception.code, "record_invalid")

    def test_a_log_line_that_is_not_json_refuses(self):
        path = self.tmp / "bad.jsonl"
        path.write_text('{"type": "metadata"}\nnot json\n', encoding="utf-8")
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(path), "session": SESSION},
                                 self.record())
        self.assertEqual(ctx.exception.code, "log_unreadable")

    def test_a_truncated_last_line_refuses(self):
        path = self.tmp / "truncated.jsonl"
        path.write_bytes((json.dumps(message("m1")) + "\n" +
                          json.dumps(message("m2"))[:40]).encode())
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(path), "session": SESSION},
                                 self.record())
        self.assertEqual(ctx.exception.code, "log_truncated")

    def test_a_line_that_is_not_an_object_refuses(self):
        path = self.tmp / "array.jsonl"
        path.write_text("[1]\n" + json.dumps(message("m1")) + "\n",
                        encoding="utf-8")
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(path), "session": SESSION},
                                 self.record())
        self.assertEqual(ctx.exception.code, "log_unreadable")

    def test_invalid_utf8_refuses(self):
        path = self.tmp / "enc.jsonl"
        path.write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(path), "session": SESSION},
                                 self.record())
        self.assertEqual(ctx.exception.code, "log_unreadable")

    def test_crlf_and_non_ascii_lines_are_read(self):
        path = self.tmp / "crlf.jsonl"
        path.write_bytes((json.dumps(message("m1", "zażółć"), ensure_ascii=False)
                          + "\r\n").encode("utf-8"))
        report = owner_coverage.check({"log": str(path), "session": SESSION},
                                      self.record(captured_ids=["m1"],
                                                  covered_ids=["m1"]))
        self.assertEqual(report.total, 1)
        self.assertTrue(report.coverage_complete, report.summary())

    def test_a_time_that_is_not_a_number_is_named_not_refused(self):
        report = self.check([prompt("msg_1", at="2026"), prompt("msg_2", at=5)],
                            captured_ids=["msg_1", "msg_2"], covered_ids=[])
        self.assertEqual(len(report.uncovered), 1, "msg_2 is read; msg_1 is named")
        self.assertEqual([item["reason"] for item in report.problems],
                         ["malformed-time"])


class Reparse(_Temp):
    def test_a_log_reached_through_a_junction_is_refused(self):
        real = self.tmp / "real"
        real.mkdir()
        write_log(real / "wire.jsonl", [prompt("msg_1")])
        link = self.tmp / "link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)],
                              capture_output=True, text=True)
        if made.returncode != 0 or not link.exists():
            self.skipTest("a junction can not be created here: " + made.stderr)
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(link / "wire.jsonl"),
                                  "session": SESSION}, self.record())
        self.assertEqual(ctx.exception.code, "log_refused")


class PlanNames(_Temp):
    def test_the_plan_recorded_uncovered_ids_are_marked(self):
        report = self.check([prompt("msg_1"), prompt("msg_2", at=2000)],
                            captured_ids=["msg_1", "msg_2"], covered_ids=["msg_1"])
        record = self.record(captured_ids=["msg_1", "msg_2"], covered_ids=["msg_1"])
        record["recorded_uncovered"] = ["msg_2"]
        report = owner_coverage.check(
            {"log": str(self.log([prompt("msg_1"), prompt("msg_2", at=2000)])),
             "session": SESSION}, record)
        self.assertTrue(report.uncovered[0]["recorded"])
        self.assertIn("plan's recorded uncovered list", report.summary())

    def test_a_window_is_named_by_its_dates(self):
        events = [prompt("msg_%d" % n, at=10_000 + n) for n in range(4)]
        report = self.check(events, captured_ids=["msg_%d" % n for n in range(4)],
                            covered_ids=[])
        self.assertRegex(report.windows[0]["label"],
                         r"^%s \d{4}-\d{2}-\d{2} .*UTC\)$" % SESSION[:8])

    def test_attribution_is_named_incomplete_with_its_owner_step(self):
        report = self.check([prompt("msg_1")], captured_ids=["msg_1"],
                            covered_ids=["msg_1"])
        self.assertTrue(any("cannot be complete before S2/P09" in note
                            for note in report.notes), report.notes)

    def test_a_field_that_is_named_but_not_read_changes_nothing(self):
        """The second source is not an option: naming one changes no output."""
        report = self.check([prompt("msg_1")], captured_ids=["msg_1"],
                            covered_ids=["msg_1"])
        record = self.record(captured_ids=["msg_1"], covered_ids=["msg_1"])
        record["second_source"] = {"path": str(self.tmp / "owner-export.json")}
        named = owner_coverage.check(
            {"log": str(self.log([prompt("msg_1")])), "session": SESSION}, record)
        self.assertEqual(named.as_dict(), report.as_dict())


class Om1Reproduction(_Temp):
    """The OM1 shape: a covered run, a long window with no lane input, and a
    handful of messages the extract could not account for."""

    def test_the_om1_shape_reproduces(self):
        events = [prompt("m%03d" % n, at=n * 1000) for n in range(1, 41)]
        events += [prompt("m%03d" % n, at=100_000 + n * 1000) for n in range(41, 69)]
        report = self.check(events,
                            captured_ids=["m%03d" % n for n in range(1, 69)],
                            covered_ids=["m%03d" % n for n in range(1, 41)])
        self.assertEqual(report.total, 68)
        self.assertEqual(len(report.uncovered), 28)
        self.assertEqual(len(report.windows), 1)
        self.assertEqual(report.windows[0]["count"], 28)
        self.assertFalse(report.complete)


class CommandLine(_Temp):
    def test_the_cli_exits_one_when_a_governor_id_is_used_twice(self):
        """S1: the command line shows the second use as unattributed."""
        import contextlib
        import hashlib
        import io
        log = self.log([prompt("msg_g", "lane, continue"),
                        prompt("msg_g", "lane, continue", at=1001)])
        record = self.tmp / "record.json"
        record.write_text(json.dumps({
            "schema_version": 1,
            "sessions": [{"session": SESSION, "captured_ids": ["msg_g"],
                          "covered_ids": ["msg_g"], "unread": []}],
            "governor_prompts": [{
                "id": "msg_g",
                "text_sha256": hashlib.sha256(b"lane, continue").hexdigest(),
                "session": SESSION, "at": "1970-01-01T00:00:00+00:00"}]}),
            encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = owner_coverage.main(["--log", str(log), "--session", SESSION,
                                        "--coverage", str(record)])
        self.assertEqual(code, 1)
        self.assertIn("unattributed", out.getvalue())

    def test_the_cli_prints_a_problem_and_exits_one(self):
        """S6: problems make the pass incomplete, are printed, and exit non-zero."""
        import contextlib
        import hashlib
        import io
        bad = {"type": "new.input", "role": "user", "promptId": "m-7",
               "content": [{"type": "text", "text": "stop"}], "time": 1500}
        log = self.log([prompt("msg_g", text="go", at=1000), bad])
        record = self.tmp / "record.json"
        record.write_text(json.dumps({
            "schema_version": 1,
            "sessions": [{"session": SESSION, "captured_ids": ["msg_g"],
                          "covered_ids": ["msg_g"], "unread": []}],
            "governor_prompts": [{
                "id": "msg_g",
                "text_sha256": hashlib.sha256(b"go").hexdigest(),
                "session": SESSION, "at": "1970-01-01T00:00:00+00:00"}]}),
            encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = owner_coverage.main(["--log", str(log), "--session", SESSION,
                                        "--coverage", str(record)])
        self.assertEqual(code, 1)
        self.assertIn("unknown-shape", out.getvalue())
        self.assertNotIn("stop", out.getvalue())

    def test_the_cli_exits_one_on_an_incomplete_pass(self):
        log = self.log([prompt("msg_1")])
        record = self.tmp / "record.json"
        record.write_text(json.dumps(self.record(captured_ids=[],
                                                 covered_ids=[])), encoding="utf-8")
        self.assertEqual(owner_coverage.main(
            ["--log", str(log), "--session", SESSION,
             "--coverage", str(record)]), 1)
        self.assertEqual(owner_coverage.main(
            ["--log", str(self.tmp / "absent.jsonl"), "--session", SESSION,
             "--coverage", str(record)]), 2)


if __name__ == "__main__":
    unittest.main()
