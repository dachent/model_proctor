#!/usr/bin/env python3
"""S2-P09 — the independent count, the custody copy and the evidence pass.

Acceptance item (`docs/steps/S2-P09.md`): `led-6-om1-pass-incomplete-reported` —
Om1::test_the_pass_is_reported_incomplete_with_44_messages.

The count is a second reader: it shares no code with `owner_input`, so a mistake
in the capture parser shows up as a mismatch instead of cancelling out. Custody
is the moment the log leaves the agent's hands: the copy is hashed, the count
runs on the copy, and five ways of losing the log each have a name. The pass is
COMPLETE only with the count matched and every message covered or unread.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import owner_count  # noqa: E402
import owner_input  # noqa: E402
import session_import  # noqa: E402
import state_schema as schema  # noqa: E402

SESSION = "00000000-1111-2222-3333-444444444444"
LANE = ">> s1/ledger"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt(msg_id, text="run the tests", origin="user", turn=0, at=1000):
    return {"type": "turn.prompt", "agentId": "main",
            "input": [{"type": "text", "text": text}],
            "origin": {"kind": origin}, "turnId": turn, "time": at,
            "promptId": msg_id}


def steer(msg_id, text="also check the second file", at=2000):
    return {"type": "prompt.steered", "agentId": "main",
            "content": [{"type": "text", "text": text}],
            "messageId": msg_id, "activePromptId": "p-run", "time": at}


def appended(msg_id, text="the same message, appended", origin="user", at=1500):
    return {"type": "context.append_message", "agentId": "main",
            "message": {"role": "user", "id": msg_id,
                        "content": [{"type": "text", "text": text}],
                        "origin": {"kind": origin}}, "time": at}


def ended(turn=0, reason="completed", at=2500):
    return {"type": "turn.ended", "agentId": "main", "turnId": turn,
            "reason": reason, "time": at}


def write_log(path, records, newline="\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + newline for record in records),
                    encoding="utf-8")
    return path


def _make_junction(link, target):
    if os.name != "nt":
        return False
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    return result.returncode == 0


class Host:
    """A host that answers for the sessions it was given."""

    def __init__(self, present):
        self.present = dict(present)

    def __call__(self, host_session_id):
        if host_session_id not in self.present:
            raise LookupError("the host has no session " + host_session_id)
        return {"session_id": host_session_id,
                "name": self.present[host_session_id]}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(
            prefix="bvh-p09-owner-count-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.control = schema.open_control(self.tmp / "state" / "control.db",
                                           create=True)
        self.addCleanup(self.control.close)
        self.trace = self.tmp / "sessions" / SESSION / "trace.db"
        self.trace.parent.mkdir(parents=True, exist_ok=True)
        self.tconn = schema.open_trace(self.trace, create=True)
        self.addCleanup(self.tconn.close)
        self.log_path = self.tmp / "wire" / "main.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.custody = self.tmp / "custody"

    def import_session(self, session=SESSION):
        return session_import.import_bootstrap(
            self.control,
            [{"name": LANE, "host_session_id": session, "bootstrap_line": 1}],
            Host({session: LANE}))

    def log(self, records):
        return write_log(self.log_path, records)

    def capture(self, records, owners=(), session=SESSION):
        owner_input.capture(self.tconn, session, self.log(records), owners=owners)
        return self.log_path

    def stored(self, session=SESSION):
        return {row["message_id"] for row in self.tconn.execute(
            "SELECT message_id FROM owner_messages WHERE session_id=?",
            (session,))}

    def close(self, records=None, **kwargs):
        if records is not None:
            self.log(records)
        return owner_count.close_session(
            self.control, self.tconn, SESSION, self.log_path, self.custody,
            **kwargs)

    def counts(self):
        return [dict(row) for row in self.control.execute(
            "SELECT * FROM session_counts ORDER BY at")]

    def copies(self):
        return [dict(row) for row in self.control.execute(
            "SELECT * FROM host_log_copies ORDER BY copied_at, id")]


class Inputs(_Base):
    def test_a_missing_log_refuses(self):
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(self.tmp / "not-there.jsonl")
        self.assertEqual(caught.exception.code, "log_missing")

    def test_an_empty_log_refuses(self):
        self.log_path.write_text("", encoding="utf-8")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(self.log_path)
        self.assertEqual(caught.exception.code, "log_empty")

    def test_a_line_that_is_not_json_refuses(self):
        self.log_path.write_text('{"type": "turn.prompt"}\nnot json\n',
                                 encoding="utf-8")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(self.log_path)
        self.assertEqual(caught.exception.code, "log_unreadable")

    def test_a_half_last_line_is_named_not_counted(self):
        self.log_path.write_text(json.dumps(prompt("m-1")) + "\n" +
                                 '{"type": "turn.pro', encoding="utf-8")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(self.log_path)
        self.assertEqual(caught.exception.code, "log_truncated")

    def test_a_log_reached_through_a_junction_is_refused(self):
        target = self.tmp / "real-logs"
        write_log(target / "main.jsonl", [prompt("m-1")])
        link = self.tmp / "linked-logs"
        if not _make_junction(link, target):
            self.skipTest("this filesystem cannot make a junction")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(link / "main.jsonl")
        self.assertEqual(caught.exception.code, "log_refused")

    def test_a_locked_log_is_lock_held(self):
        self.log([prompt("m-1")])
        hold = _hold(self, self.log_path, 0.4)
        try:
            with self.assertRaises(owner_count.CountRefused) as caught:
                owner_count.read_log(self.log_path)
        finally:
            hold()
        self.assertEqual(caught.exception.code, "log_locked")


def _hold(case, path, seconds):
    """Hold `path` open with share mode 0; returns the release callable."""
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
    timer = threading.Timer(seconds, release)
    timer.start()
    case.addCleanup(timer.join, 5)
    case.addCleanup(release)
    return release


class _Registered(_Base):
    """A session that `S2-P01` imported: custody rows hang from it."""

    def setUp(self):
        super().setUp()
        self.import_session()


class Mutated(_Base):
    def test_a_capture_that_drops_a_midturn_message_is_a_mismatch(self):
        records = [prompt("m-1", "start", at=1000),
                   steer("m-2", "no, the other file", at=1600),
                   ended(0, at=2000),
                   prompt("m-3", "continue", turn=1, at=3000)]
        self.capture(records)
        self.assertTrue(owner_count.compare(
            owner_count.read_log(self.log_path), self.stored())["match"])

        other = self.tmp / "sessions" / "second" / "trace.db"
        other.parent.mkdir(parents=True, exist_ok=True)
        second = schema.open_trace(other, create=True)
        self.addCleanup(second.close)
        original = owner_input._message_records
        owner_input._message_records = lambda parsed: [
            item for item in original(parsed) if item["id"] != "m-2"]
        try:
            owner_input.capture(second, SESSION, self.log_path)
        finally:
            owner_input._message_records = original
        stored = {row["message_id"] for row in second.execute(
            "SELECT message_id FROM owner_messages")}
        comparison = owner_count.compare(owner_count.read_log(self.log_path),
                                         stored)
        self.assertFalse(comparison["match"])
        self.assertEqual(comparison["missing_in_store"], ["m-2"])
        self.assertEqual(comparison["missing_in_log"], [])


class Custody(_Registered):
    def test_the_copy_is_hashed_and_a_second_copy_adds_nothing(self):
        self.log([prompt("m-1")])
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody)
        second = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                             self.custody)
        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(first["sha256"],
                         hashlib.sha256(Path(first["path"]).read_bytes()).hexdigest())
        rows = self.copies()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sha256"], first["sha256"])
        self.assertEqual(rows[0]["bytes"], Path(first["path"]).stat().st_size)

    def test_a_log_that_changes_while_it_is_copied_is_named(self):
        self.log([prompt("m-1"), prompt("m-2", at=1100)])

        def reader(path):
            before = Path(path).read_bytes()
            with open(path, "ab") as stream:
                stream.write(b'{"type": "turn.prompt", "promptId": "m-3"}\n')
            return before

        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody, reader=reader)
        self.assertEqual(caught.exception.code, "log_changed_during_copy")
        self.assertEqual(self.copies(), [], "nothing was recorded as a copy")

    def test_a_log_shorter_than_the_last_copy_is_named(self):
        self.log([prompt("m-1", at=1000), prompt("m-2", at=1100),
                  prompt("m-3", at=1200)])
        owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                    self.custody)
        self.log([prompt("m-1", at=1000)])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "log_shrank")

    def test_a_destination_with_other_bytes_is_not_overwritten(self):
        self.log([prompt("m-1")])
        dest = self.custody / SESSION / "main.jsonl"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"someone else's copy")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "custody_copy_exists")
        self.assertEqual(dest.read_bytes(), b"someone else's copy",
                         "custody is append-only")

    def test_a_destination_that_is_a_folder_is_custody_unwritable(self):
        self.log([prompt("m-1")])
        destination = self.custody / SESSION / "main.jsonl"
        destination.mkdir(parents=True)
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "custody_unwritable")

    def test_the_same_bytes_under_another_custody_root_are_refused(self):
        self.log([prompt("m-1")])
        owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                    self.custody)
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.tmp / "other-custody")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)

    def test_the_count_runs_on_the_copy_and_records_both_sides(self):
        self.capture([prompt("p-gov-1", "run the tests"),
                      appended("p-gov-1", "run the tests", at=1000),
                      appended("m-own-1", "also read the log", at=1200)])
        result = self.close()
        self.assertEqual(result["count"]["count"], 2)
        self.assertTrue(result["comparison"]["match"], result["comparison"])
        self.assertEqual(Path(result["copy"]["path"]).parent,
                         self.custody / SESSION)
        row = self.counts()[0]
        self.assertEqual(row["mismatch"], 0)
        self.assertEqual(row["owner_messages"] + row["governor_prompts"] +
                         row["unattributed"], 2)
        self.assertEqual(row["oracle_source"], "custody_copy")


class Om1(_Registered):
    """The pass with the replay's shape: 1,200 messages, 44 in no lane input."""

    def test_the_pass_is_reported_incomplete_with_44_messages(self):
        total = 1200
        ids = ["om1-%04d" % number for number in range(1, total + 1)]
        records = [prompt(msg_id, "message %d" % number, at=1700000000000 + number)
                   for number, msg_id in enumerate(ids, 1)]
        self.capture(records)
        self.close()
        missing = ids[499:543]
        self.assertEqual(len(missing), 44)
        covered = [msg_id for msg_id in ids if msg_id not in set(missing)]

        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace, "log": self.log_path}],
            [{"session": SESSION, "lane": LANE, "ids": covered}])
        self.assertFalse(result["complete"])
        session = result["sessions"][0]
        self.assertEqual(sorted(item["id"] for item in session["uncovered"]),
                         sorted(missing))
        self.assertEqual(len(session["windows"]), 1)
        self.assertEqual(session["windows"][0]["count"], 44)
        self.assertEqual(sorted(session["windows"][0]["ids"]), sorted(missing))
        self.assertEqual(session["not_captured"], [])
        self.assertTrue(session["coverage_complete"] is False)

        done = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace, "log": self.log_path}],
            [{"session": SESSION, "lane": LANE, "ids": ids}])
        self.assertTrue(done["complete"], done["reasons"])
        self.assertEqual(done["sessions"][0]["windows"], [])


class Pass(_Registered):
    def test_complete_coverage_with_a_count_mismatch_is_not_a_pass(self):
        self.capture([prompt("m-1", "one", at=1000),
                      steer("m-1", "other text, same id", at=1100),
                      prompt("m-2", "two", at=1200)])
        result = self.close([prompt("m-1", "one", at=1000),
                             steer("m-1", "other text, same id", at=1100),
                             prompt("m-2", "two", at=1200)])
        self.assertEqual(result["comparison"]["double"], ["m-1"])
        self.assertEqual(self.counts()[0]["mismatch"], 1)
        finished = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace, "log": self.log_path}],
            [{"session": SESSION, "lane": LANE, "ids": ["m-1", "m-2"]}])
        self.assertTrue(finished["sessions"][0]["coverage_complete"])
        self.assertFalse(finished["complete"],
                         "the count did not match, so the pass is not complete")
        self.assertIn("mismatch", " ".join(finished["reasons"]))

    def test_a_session_with_no_count_is_unfinished_never_zero(self):
        self.capture([prompt("m-1")])
        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace, "log": self.log_path}],
            [{"session": SESSION, "lane": LANE, "ids": ["m-1"]}])
        self.assertTrue(result["sessions"][0]["coverage_complete"])
        self.assertFalse(result["complete"])
        self.assertIn("no count", " ".join(result["reasons"]))

    def test_an_unread_message_with_its_reason_completes_the_pass(self):
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=1200)])
        owner_input.mark_unread(self.tconn, SESSION, ["m-2"],
                                "the lane's input file ends before it")
        self.close()
        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace, "log": self.log_path}],
            [{"session": SESSION, "lane": LANE, "ids": ["m-1"]}])
        self.assertTrue(result["complete"], result["reasons"])
        self.assertEqual(result["sessions"][0]["unread"][0]["id"], "m-2")

    def test_a_lane_input_that_is_not_an_object_refuses(self):
        self.capture([prompt("m-1")])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.evidence_pass(
                self.control,
                [{"session": SESSION, "trace": self.trace, "log": self.log_path}],
                ["not an object"])
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_a_session_without_an_id_refuses(self):
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.evidence_pass(self.control, [{"log": self.log_path}])
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Store(_Registered):
    def test_a_control_store_that_is_not_a_control_store_refuses(self):
        self.log([prompt("m-1")])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.evidence_pass(
                self.tconn,
                [{"session": SESSION, "trace": self.trace,
                  "log": self.log_path}])
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_a_session_that_is_not_imported_is_not_bound(self):
        self.log([prompt("m-1")])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, "not-imported",
                                        self.log_path, self.custody)
        self.assertEqual(caught.exception.code, ifc.REQUEST_NOT_BOUND)

    def test_a_locked_control_store_is_lock_held(self):
        self.capture([prompt("m-1")])
        other = schema.open_control(self.tmp / "state" / "control.db")
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        self.addCleanup(other.execute, "ROLLBACK")
        self.control.execute("PRAGMA busy_timeout=100")
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)


class WholeWay(_Base):
    def test_the_whole_way_through_the_real_stores(self):
        """import -> prompt -> log -> capture -> copy -> count -> pass."""
        result = session_import.import_bootstrap(
            self.control,
            [{"name": LANE, "host_session_id": SESSION, "bootstrap_line": 1}],
            Host({SESSION: LANE}))
        self.assertEqual([one["sid"] for one in result["imported"]], [SESSION])

        self.assertTrue(owner_input.record_prompt(
            self.tconn, "p-gov-1", SESSION, "run the tests", "prompt")["prompt_id"])
        records = [prompt("p-gov-1", "run the tests", at=1000),
                   appended("p-gov-1", "run the tests", at=1000),
                   appended("m-own-1", "also read the log", at=1200),
                   steer("m-sib-1", "post the result somewhere else", at=1300),
                   ended(0, at=2000)]
        self.capture(records, owners={"m-own-1"})
        rows = {row["message_id"]: row["attribution"] for row in self.tconn.execute(
            "SELECT message_id, attribution FROM owner_messages")}
        self.assertEqual(rows, {"p-gov-1": "governor", "m-own-1": "owner",
                                "m-sib-1": "unattributed"})

        closed = self.close()
        self.assertTrue(closed["comparison"]["match"], closed["comparison"])
        self.assertEqual(closed["count"]["count"], 3)
        self.assertTrue(Path(closed["copy"]["path"]).is_file())
        self.assertEqual(self.counts()[0]["mismatch"], 0)

        done = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace,
              "log": closed["copy"]["path"]}],
            [{"session": SESSION, "lane": LANE,
              "ids": ["p-gov-1", "m-own-1", "m-sib-1"]}])
        self.assertTrue(done["complete"], done["reasons"])
        self.assertTrue(done["sessions"][0]["coverage_complete"])


if __name__ == "__main__":
    unittest.main()
