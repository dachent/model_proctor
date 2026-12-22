#!/usr/bin/env python3
"""The LED-6 owner-message coverage check (plan 4.3 S11-inc R8).

The count oracle is the host log itself, not the capture parser: a record whose
message role is `user` and whose origin is the owner (not an injection, not a
task notification), deduplicated by message id across `turn.prompt` and
`context.append_message`. A governor prompt carries a prompt id the governor
recorded; a message with that id and the recorded text hash is the governor's,
the same id with other text is unattributed, and a user message whose id matches
nothing recorded is reported as unattributed (another holder of the token can
send one) -- never counted as the owner's without a second source.

The pass is complete only when every owner message of the log is captured, is in
at least one lane input, or is listed as unread with a reason. Everything else
is reported: the uncovered messages, the stretches with no lane input at all
(the undumped window), the messages the capture missed, and the unattributed
ones. A missing, empty or unreadable log or record refuses.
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

SESSION = "a56c0d95-f7bf-4c67-b00e-b09385f4f878"


def message(msg_id, text="do the thing", origin="user", role="user", at=1000):
    return {"type": "context.append_message", "agentId": "main",
            "message": {"role": role, "content": [{"type": "text", "text": text}],
                        "id": msg_id, "origin": {"kind": origin}},
            "time": at}


def prompt(msg_id, text="do the thing", origin="user", at=1000):
    return {"type": "turn.prompt", "agentId": "main",
            "input": [{"type": "text", "text": text}],
            "origin": {"kind": origin}, "promptId": msg_id, "turnId": 0,
            "time": at}


def injection(msg_id, at=1000):
    return message(msg_id, text="<system-reminder>date</system-reminder>",
                   origin="injection", at=at)


def write_log(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n",
                    encoding="utf-8")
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


class Count(_Temp):
    def test_the_count_is_the_logs_own_role_count(self):
        log = self.log([prompt("msg_1"), message("msg_1"),
                        injection("msg_x"), message("msg_2", at=2000)])
        report = owner_coverage.check({"log": str(log), "session": SESSION},
                                      self.record())
        self.assertEqual(report.total, 2)
        self.assertEqual(sorted(report.owner_ids), ["msg_1", "msg_2"])

    def test_a_prompt_and_its_appended_message_count_once(self):
        log = self.log([prompt("msg_1"), message("msg_1")])
        report = owner_coverage.check({"log": str(log), "session": SESSION},
                                      self.record(captured_ids=["msg_1"],
                                                  covered_ids=["msg_1"]))
        self.assertEqual(report.total, 1)
        self.assertTrue(report.complete, report.summary())

    def test_a_governor_prompt_is_not_owner_input(self):
        log = self.log([prompt("msg_1"), message("msg_1"),
                        prompt("msg_g", text="lane, continue", origin="user")])
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1"], covered_ids=["msg_1"],
                        governor_prompts=[{"id": "msg_g",
                                           "text_sha256": digest}]))
        self.assertEqual(report.total, 1)
        self.assertEqual(report.governor, ["msg_g"])
        self.assertTrue(report.complete, report.summary())

    def test_a_copied_prompt_id_with_other_text_is_unattributed(self):
        log = self.log([prompt("msg_1"), message("msg_1"),
                        prompt("msg_g", text="something else")])
        import hashlib
        digest = hashlib.sha256(b"lane, continue").hexdigest()
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1"], covered_ids=["msg_1"],
                        governor_prompts=[{"id": "msg_g",
                                           "text_sha256": digest}]))
        self.assertEqual(report.unattributed, ["msg_g"])
        self.assertFalse(report.complete)
        self.assertIn("unattributed", report.summary())


class Coverage(_Temp):
    def test_every_uncovered_message_is_listed(self):
        log = self.log([prompt("msg_1"), prompt("msg_2", at=2000)])
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1", "msg_2"],
                        covered_ids=["msg_1"]))
        self.assertEqual([m["id"] for m in report.uncovered], ["msg_2"])
        self.assertFalse(report.complete)
        self.assertIn("msg_2", report.summary())

    def test_a_message_the_capture_missed_is_reported(self):
        log = self.log([prompt("msg_1"), prompt("msg_2", at=2000)])
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1"], covered_ids=["msg_1"]))
        self.assertEqual([m["id"] for m in report.not_captured], ["msg_2"])
        self.assertFalse(report.complete)

    def test_an_undumped_window_is_reported(self):
        events = [prompt("msg_1", at=1000), prompt("msg_2", at=2000)]
        events += [prompt("msg_%d" % n, at=10_000 + n) for n in range(3, 8)]
        log = self.log(events)
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1", "msg_2"],
                        covered_ids=["msg_1", "msg_2"]))
        self.assertEqual(len(report.windows), 1)
        window = report.windows[0]
        self.assertEqual(window["count"], 5)
        self.assertEqual((window["start_ms"], window["end_ms"]),
                         (10_003, 10_007))
        self.assertIn("undumped window", report.summary())

    def test_an_unread_message_with_a_reason_is_listed_not_uncovered(self):
        log = self.log([prompt("msg_1"), prompt("msg_2", at=2000)])
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1", "msg_2"],
                        covered_ids=["msg_1"],
                        unread=[{"id": "msg_2", "reason": "out of scope"}]))
        self.assertEqual(report.uncovered, [])
        self.assertEqual([m["id"] for m in report.unread], ["msg_2"])
        self.assertTrue(report.complete, report.summary())
        self.assertIn("out of scope", report.summary())

    def test_an_unread_entry_without_a_reason_is_not_complete(self):
        log = self.log([prompt("msg_1")])
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1"], covered_ids=[],
                        unread=[{"id": "msg_1", "reason": ""}]))
        self.assertFalse(report.complete)

    def test_a_covered_id_the_log_does_not_hold_is_reported(self):
        log = self.log([prompt("msg_1")])
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1"], covered_ids=["msg_1", "msg_x"]))
        self.assertEqual(report.unknown_coverage, ["msg_x"])

    def test_a_record_for_another_session_is_reported(self):
        log = self.log([prompt("msg_1")])
        report = owner_coverage.check({"log": str(log), "session": SESSION},
                                      {"schema_version": 1, "sessions": [
                                          {"session": "another",
                                           "captured_ids": [], "covered_ids": [],
                                           "unread": []}]})
        self.assertIn("another", report.missing_sessions)
        self.assertFalse(report.complete)

    def test_every_captured_message_must_be_covered_or_unread(self):
        log = self.log([prompt("msg_1"), prompt("msg_2", at=2000)])
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=["msg_1", "msg_2"], covered_ids=["msg_1"]))
        self.assertEqual([m["id"] for m in report.not_covered], ["msg_2"])


class Inputs(_Temp):
    def test_a_missing_log_refuses(self):
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(self.tmp / "absent.jsonl"),
                                  "session": SESSION}, self.record())
        self.assertEqual(ctx.exception.code, "log_missing")

    def test_an_empty_log_refuses(self):
        log = self.log([])
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(log), "session": SESSION},
                                 self.record())
        self.assertEqual(ctx.exception.code, "log_empty")

    def test_a_log_with_no_owner_message_is_incomplete_not_a_pass(self):
        log = self.log([injection("msg_x")])
        report = owner_coverage.check({"log": str(log), "session": SESSION},
                                      self.record())
        self.assertEqual(report.total, 0)
        self.assertFalse(report.complete)
        self.assertIn("no owner message", report.summary())

    def test_an_unreadable_record_refuses(self):
        log = self.log([prompt("msg_1")])
        bad = self.tmp / "record.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(log), "session": SESSION},
                                 str(bad))
        self.assertEqual(ctx.exception.code, "record_unreadable")

    def test_a_record_of_the_wrong_shape_refuses(self):
        log = self.log([prompt("msg_1")])
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(log), "session": SESSION},
                                 {"sessions": "not a list"})
        self.assertEqual(ctx.exception.code, "record_invalid")

    def test_a_log_line_that_is_not_json_refuses(self):
        log = self.tmp / "bad.jsonl"
        log.write_text('{"type": "metadata"}\nnot json\n', encoding="utf-8")
        with self.assertRaises(owner_coverage.CoverageRefused) as ctx:
            owner_coverage.check({"log": str(log), "session": SESSION},
                                 self.record())
        self.assertEqual(ctx.exception.code, "log_unreadable")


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


class Om1Reproduction(_Temp):
    """The shape of the OM1 pass: a long covered run, a 5.5 h window with no lane
    input at all, and a capture that missed a handful of mid-turn messages."""

    def test_the_om1_shape_reproduces(self):
        events = [prompt("msg_%03d" % n, at=n * 1000) for n in range(1, 41)]
        events += [prompt("msg_%03d" % n, at=100_000 + n * 1000)
                   for n in range(41, 69)]
        log = self.log(events)
        covered = ["msg_%03d" % n for n in range(1, 41)]
        captured = covered + ["msg_041", "msg_042"]
        report = owner_coverage.check(
            {"log": str(log), "session": SESSION},
            self.record(captured_ids=captured, covered_ids=covered))
        self.assertEqual(report.total, 68)
        self.assertEqual(len(report.uncovered), 28)
        self.assertEqual(len(report.not_captured), 26)
        self.assertEqual(len(report.windows), 1)
        self.assertEqual(report.windows[0]["count"], 28)
        self.assertFalse(report.complete)


class CommandLine(_Temp):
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
