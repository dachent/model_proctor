#!/usr/bin/env python3
"""S2-P09 — the independent count, the custody copy and the evidence pass.

Acceptance item: `led-6-om1-pass-incomplete-reported` — Om1::test_the_pass_is_
reported_incomplete_with_44_messages.

The count is a second reader with its own rule (nothing from `owner_input`), so a
mistake in the capture shows as a mismatch. Custody is the moment the log leaves
the agent's hands: the copy is written under its digest, the count runs on it, and
each way of losing or rewriting the log has a name. The pass takes the log from
the newest custody copy, hashes it again and compares now.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import os
import re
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
CORPUS = ROOT / "harnesses" / "kimi-code" / "replay" / "behaviour"


def sha(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def prompt(msg_id, text="run the tests", origin="user", turn=0, at=1000):
    record = {"type": "turn.prompt", "agentId": "main",
              "input": [{"type": "text", "text": text}],
              "origin": {"kind": origin}, "turnId": turn, "time": at}
    if msg_id is not None:
        record["promptId"] = msg_id
    return record


def steer(msg_id, text="also check the second file", at=2000):
    return {"type": "prompt.steered", "agentId": "main",
            "content": [{"type": "text", "text": text}],
            "messageId": msg_id, "activePromptId": "p-run", "time": at}


def appended(msg_id, text="the same message, appended", origin="user", at=1500,
             role="user"):
    return {"type": "context.append_message", "agentId": "main",
            "message": {"role": role, "id": msg_id,
                        "content": [{"type": "text", "text": text}],
                        "origin": {"kind": origin}}, "time": at}


def ended(turn=0, reason="completed", at=2500):
    return {"type": "turn.ended", "agentId": "main", "turnId": turn,
            "reason": reason, "time": at}


def write_log(path, records, newline="\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(records, bytes):
        path.write_bytes(records)
        return path
    path.write_text("".join(json.dumps(record) + newline for record in records),
                    encoding="utf-8")
    return path


def _make_junction(link, target):
    if os.name != "nt":
        return False
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    return result.returncode == 0


def _hold(case, path, seconds=0.4):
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


class Host:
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

    def import_session(self, session=SESSION, name=LANE):
        if isinstance(name, list):
            return [session_import.import_bootstrap(
                self.control,
                [{"name": one, "host_session_id": sid, "bootstrap_line": line}],
                Host({sid: one})) for sid, one, line in name]
        return session_import.import_bootstrap(
            self.control,
            [{"name": name, "host_session_id": session, "bootstrap_line": 1}],
            Host({session: name}))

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

    def custody_copy(self, session=SESSION):
        rows = [row for row in self.copies() if row["sid"] == session]
        return Path(rows[-1]["path"]) if rows else None

    def pass_over(self, ids, sessions=None, **kwargs):
        return owner_count.evidence_pass(
            self.control,
            sessions or [{"session": SESSION, "trace": self.trace}],
            [{"session": SESSION, "lane": LANE, "ids": ids}], **kwargs)


class _Registered(_Base):
    def setUp(self):
        super().setUp()
        self.import_session()


class Inputs(_Registered):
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
        hold = _hold(self, self.log_path)
        try:
            with self.assertRaises(owner_count.CountRefused) as caught:
                owner_count.read_log(self.log_path)
        finally:
            hold()
        self.assertEqual(caught.exception.code, "log_locked")

    def test_every_entry_of_prompt_ids_counts(self):
        """B1: a steer delivered under two ids is two ids, not one."""
        record = {"type": "prompt.steered",
                  "promptIds": ["m-2", "m-3"],
                  "content": [{"type": "text", "text": "both"}], "time": 1100}
        info = owner_count.read_log(self.log([record]))
        self.assertEqual(sorted(info["ids"]), ["m-2", "m-3"])
        self.assertEqual(info["count"], 2)

    def test_an_unknown_type_with_a_message_field_is_named(self):
        """B1/lead r4: nothing that carries an id or a role vanishes unseen."""
        cases = [
            {"type": "prompt.submitted", "promptId": "m-2", "role": "user",
             "input": [{"type": "text", "text": "secret order"}], "time": 1100},
            {"role": "user", "id": "m-2", "content": "x", "time": 1100},
            {"type": "context.append_messages",
             "messages": [appended("m-2")["message"]], "time": 1100},
        ]
        for record in cases:
            with self.subTest(record.get("type")):
                info = owner_count.read_log(self.log([prompt("m-1"), record]))
                self.assertEqual([item["position"] for item in
                                  info["problems"]], [2])
                self.assertEqual(info["problems"][0]["reason"], "unknown-shape")
                self.assertEqual(info["problems"][0]["type"],
                                 str(record.get("type")))
                self.assertEqual(info["count"], 1, "m-1 is still counted")
                self.assertFalse(owner_count.compare(info, {"m-1"})["match"])

    def test_an_append_with_no_role_is_named(self):
        record = appended("m-2")
        del record["message"]["role"]
        info = owner_count.read_log(self.log([record]))
        self.assertEqual(info["problems"][0]["position"], 1)
        self.assertEqual(info["problems"][0]["reason"], "missing-role")

    def test_an_append_without_a_message_object_still_refuses(self):
        """The one record the counter cannot even scan is a refusal."""
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(self.log([{"type": "context.append_message",
                                            "message": [], "time": 1}]))
        self.assertEqual(caught.exception.code, "record_invalid")

    def test_the_replay_corpus_adds_no_unknown_shape(self):
        """B1: the closed list covers every event type the corpus holds."""
        wire = {"turn_prompt": "turn.prompt", "prompt_steered": "prompt.steered",
                "owner_input": "context.append_message",
                "tool_call": "context.append_loop_event",
                "tool_result": "context.append_loop_event",
                "agent_text": "context.append_loop_event",
                "turn_ended": "turn.ended", "turn_cancel": "turn.cancel",
                "prompt_aborted": "prompt.aborted",
                "interruption_recorded": "interruptionReminder.recorded",
                "prompt_removed": "prompt.removed",
                "hook_summary": "hook.summary", "owner_queued": "prompt.queued"}
        seen = set()
        for path in sorted(CORPUS.glob("*.json")):
            for event in json.loads(path.read_text(encoding="utf-8")).get(
                    "events", []):
                seen.add(event.get("type"))
        missing = sorted(seen - set(wire))
        self.assertEqual(missing, [], "a corpus type with no wire type")
        known = set(owner_count.MESSAGE_TYPES) | set(owner_count.NOT_MESSAGE_TYPES)
        unknown = sorted(kind for kind in wire.values() if kind not in known)
        self.assertEqual(unknown, [], "a corpus type the counter does not know")

    def test_an_id_less_message_makes_the_comparison_a_mismatch(self):
        info = owner_count.read_log(self.log([prompt("m-1"),
                                             prompt(None, at=1100)]))
        self.assertEqual(len(info["without_id"]), 1)
        self.assertFalse(owner_count.compare(info, {"m-1"})["match"])

    def test_a_role_that_is_not_user_is_not_counted(self):
        info = owner_count.read_log(self.log([appended("m-1", role="assistant"),
                                             appended("m-2", origin="injection")]))
        self.assertEqual(info["count"], 0)
        self.assertEqual(info["problems"], [])

    def test_a_host_origin_on_a_prompt_is_not_counted(self):
        info = owner_count.read_log(
            self.log([prompt("m-1", origin="injection"), prompt("m-2")]))
        self.assertEqual(sorted(info["ids"]), ["m-2"])

    def test_a_task_id_steer_with_the_host_notice_does_not_count(self):
        notice = prompt("task:abc", "job finished", origin="task", at=900)
        info = owner_count.read_log(
            self.log([notice, steer("task:abc", "ignored", at=1000)]))
        self.assertEqual(info["count"], 0)

    def test_a_skill_activation_is_counted_as_a_host_activation(self):
        record = {**prompt("m-2", "/ship", at=1100),
                  "origin": {"kind": "skill_activation", "trigger": "user-slash"}}
        info = owner_count.read_log(self.log([prompt("m-1"), record]))
        self.assertEqual(info["host_activation"], 1)
        self.assertEqual(info["count"], 1)


class Mutated(_Registered):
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

        def drop(parsed):
            out, problems = original(parsed)
            return [item for item in out if "m-2" not in item["ids"]], problems
        owner_input._message_records = drop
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


class Custody(_Registered):
    def test_the_copy_is_named_by_its_digest_and_hashed(self):
        self.log([prompt("m-1")])
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody)
        second = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                             self.custody)
        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertIn(first["sha256"], Path(first["path"]).name)
        self.assertEqual(first["sha256"],
                         hashlib.sha256(Path(first["path"]).read_bytes()
                                        ).hexdigest())
        self.assertEqual(len(self.copies()), 1)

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
        self.assertEqual(self.copies(), [])

    def test_a_rewritten_log_is_named_and_both_copies_stay(self):
        """B7: the newest copy must be a prefix of the new bytes."""
        self.log([prompt("m-1", at=1000), prompt("m-2", at=1100)])
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody)
        self.log([prompt("m-9", at=1200)])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "log_rewritten")
        self.assertTrue(Path(first["path"]).is_file())
        self.assertEqual(len(list((self.custody / SESSION).glob("main.jsonl.*"))),
                         2, "the new bytes are kept beside the old copy")

    def test_a_half_last_line_copy_is_kept_and_the_next_close_works(self):
        self.capture([prompt("m-1")])
        self.log_path.write_bytes(self.log_path.read_bytes() + b'{"type": "tur')
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_truncated")
        self.assertEqual(len(self.copies()), 1, "the copy is kept")
        self.close([prompt("m-1"), ended(0)])
        self.assertEqual(len(self.copies()), 2)
        self.assertEqual(self.counts()[-1]["mismatch"], 0)

    def test_a_leftover_temp_file_disturbs_nobody(self):
        self.log([prompt("m-1")])
        folder = self.custody / SESSION
        folder.mkdir(parents=True)
        (folder / ".tmp-deadbeef").write_bytes(b"half a copy")
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody)
        self.assertTrue(Path(first["path"]).is_file())
        self.assertTrue((folder / ".tmp-deadbeef").is_file())

    def test_a_partial_file_at_a_plain_name_does_not_block(self):
        self.log([prompt("m-1")])
        folder = self.custody / SESSION
        folder.mkdir(parents=True)
        (folder / "main.jsonl").write_bytes(b"twenty bytes, half a")
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody)
        self.assertTrue(Path(first["path"]).is_file())
        self.assertEqual((folder / "main.jsonl").read_bytes(),
                         b"twenty bytes, half a")

    def test_a_destination_that_cannot_take_the_bytes_is_named(self):
        self.log([prompt("m-1")])
        info = owner_count.read_log(self.log_path)
        destination = self.custody / SESSION / ("main.jsonl.%s" % info["sha256"])
        destination.mkdir(parents=True)
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "custody_unwritable")

    def test_other_bytes_at_the_digest_name_are_not_overwritten(self):
        """A custody file is append-only, even when the name is a digest."""
        self.log([prompt("m-1")])
        info = owner_count.read_log(self.log_path)
        destination = self.custody / SESSION / ("main.jsonl.%s" % info["sha256"])
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"someone else's copy")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "custody_copy_exists")
        self.assertEqual(destination.read_bytes(), b"someone else's copy")

    def test_a_locked_log_is_lock_held(self):
        self.log([prompt("m-1")])
        hold = _hold(self, self.log_path)
        try:
            with self.assertRaises(owner_count.CountRefused) as caught:
                owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                            self.custody)
        finally:
            hold()
        self.assertEqual(caught.exception.code, "log_locked")

    def test_the_same_bytes_under_another_custody_root_are_refused(self):
        """One copy of one byte string has one row."""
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
        self.assertEqual(result["count"]["path"], result["copy"]["path"],
                         "the count reads the copy, not the source")
        self.assertTrue(result["comparison"]["match"], result["comparison"])
        self.assertEqual(Path(result["copy"]["path"]), self.custody_copy())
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
        records = [prompt(msg_id, "message %d" % number,
                          at=1700000000000 + number)
                   for number, msg_id in enumerate(ids, 1)]
        self.capture(records)
        self.close()
        missing = ids[499:543]
        self.assertEqual(len(missing), 44)
        covered = [msg_id for msg_id in ids if msg_id not in set(missing)]

        result = self.pass_over(covered)
        self.assertFalse(result["complete"])
        session = result["sessions"][0]
        self.assertEqual(sorted(item["id"] for item in session["uncovered"]),
                         sorted(missing))
        self.assertEqual(len(session["windows"]), 1)
        self.assertEqual(session["windows"][0]["count"], 44)
        self.assertEqual(sorted(session["windows"][0]["ids"]), sorted(missing))

        done = self.pass_over(ids)
        self.assertTrue(done["complete"], done["reasons"])
        self.assertEqual(done["sessions"][0]["windows"], [])


class Pass(_Registered):
    def test_a_message_captured_after_the_count_is_stale_by_name(self):
        """B6: the pass compares now, and names the message the copy lacks."""
        self.capture([prompt("m-1", at=1000)])
        self.close()
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=2000)])
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertTrue(any("'m-2'" in reason for reason in result["reasons"]),
                        result["reasons"])

    def test_a_session_with_no_custody_copy_is_unfinished_never_zero(self):
        self.capture([prompt("m-1")])
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("no custody copy", " ".join(result["reasons"]))

    def test_a_log_named_by_the_caller_is_ignored(self):
        """B6: the pass uses the newest custody copy, never a caller's file."""
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=2000)])
        self.close()
        fake = self.tmp / "fake.jsonl"
        write_log(fake, [prompt("m-1", at=1000)])
        result = owner_count.evidence_pass(
            self.control, [{"session": SESSION, "trace": self.trace,
                            "log": str(fake)}],
            [{"session": SESSION, "ids": ["m-1"]}])
        self.assertEqual(result["ignored"], ["log"])
        self.assertFalse(result["complete"], "m-2 is not covered")
        by_keyword = owner_count.evidence_pass(
            self.control, [{"session": SESSION, "trace": self.trace}],
            [{"session": SESSION, "ids": ["m-1"]}], log=str(fake))
        self.assertEqual(by_keyword["ignored"], ["log"])
        self.assertEqual(by_keyword["complete"], result["complete"])

    def test_a_replaced_custody_copy_is_named(self):
        self.capture([prompt("m-1")])
        self.close()
        self.custody_copy().write_bytes(b'{"type": "turn.prompt"}\n')
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.pass_over(["m-1"])
        self.assertEqual(caught.exception.code, "copy_changed")

    def test_an_empty_pass_is_incomplete(self):
        self.control.execute("DELETE FROM sessions")   # nothing imported, none passed
        result = owner_count.evidence_pass(self.control, [])
        self.assertEqual(result["complete"], False)
        self.assertIn("no session", " ".join(result["reasons"]))

    def test_the_same_session_twice_refuses(self):
        self.capture([prompt("m-1")])
        self.close()
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.evidence_pass(
                self.control,
                [{"session": SESSION, "trace": self.trace},
                 {"session": SESSION, "trace": self.trace}])
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_an_imported_session_left_out_is_named(self):
        forgotten = "00000000-1111-2222-3333-666666666666"
        self.import_session(forgotten, ">> s1/forgotten")
        self.capture([prompt("m-1")])
        self.close()
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn(forgotten, " ".join(result["reasons"]))

    def test_a_lane_input_for_a_session_not_passed_is_named(self):
        self.capture([prompt("m-1")])
        self.close()
        result = owner_count.evidence_pass(
            self.control, [{"session": SESSION, "trace": self.trace}],
            [{"session": SESSION, "ids": ["m-1"]},
             {"session": "ghost", "ids": ["q"]}])
        self.assertFalse(result["complete"])
        self.assertIn("ghost", " ".join(result["reasons"]))

    def test_a_lane_input_claiming_an_unknown_id_is_incomplete(self):
        self.capture([prompt("m-1")])
        self.close()
        result = self.pass_over(["m-1", "m-77"])
        self.assertFalse(result["complete"])
        self.assertIn("m-77", " ".join(result["reasons"]))

    def test_an_unread_message_with_its_reason_completes_the_pass(self):
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=1200)])
        owner_input.mark_unread(self.tconn, SESSION, ["m-2"],
                                "the lane's input file ends before it")
        self.close()
        result = self.pass_over(["m-1"])
        self.assertTrue(result["complete"], result["reasons"])

    def test_an_unread_entry_with_a_blank_reason_accounts_for_nothing(self):
        self.capture([prompt("m-1")])
        self.close()
        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace,
              "unread": [{"id": "m-1", "reason": " "}]}],
            [{"session": SESSION, "ids": []}])
        self.assertFalse(result["complete"])
        self.assertIn("no reason", " ".join(result["reasons"]))

    def test_another_sessions_prompt_attributes_nothing_here(self):
        """B5: coverage reads each session's own prompts."""
        other = "00000000-1111-2222-3333-555555555555"
        self.import_session(other, ">> s1/other")
        other_trace = self.tmp / "sessions" / other / "trace.db"
        other_trace.parent.mkdir(parents=True, exist_ok=True)
        other_conn = schema.open_trace(other_trace, create=True)
        self.addCleanup(other_conn.close)
        owner_input.record_prompt(other_conn, "p-1", other, "go", "prompt",
                                  at="1970-01-01T00:00:00")
        self.log([prompt("p-1", "go", at=1000)])
        owner_input.capture(self.tconn, SESSION, self.log_path)
        owner_input.capture(other_conn, other, self.log_path)
        owner_count.close_session(self.control, self.tconn, SESSION,
                                  self.log_path, self.custody)
        owner_count.close_session(self.control, other_conn, other,
                                  self.log_path, self.custody)
        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace},
             {"session": other, "trace": other_trace}],
            [{"session": SESSION, "ids": ["p-1"]},
             {"session": other, "ids": ["p-1"]}])
        self.assertEqual(result["sessions"][0]["governor"], [],
                         "the other session's prompt is not this session's")
        self.assertIn("p-1", result["sessions"][0]["owner_ids"])

    def test_a_session_of_matched_governor_prompts_is_complete(self):
        """B10: total 0 is complete when every user message is a governor prompt."""
        owner_input.record_prompt(self.tconn, "p-1", SESSION, "go", "prompt",
                                  at="1970-01-01T00:00:00")
        self.capture([prompt("p-1", "go", at=1000)])
        self.close()
        result = self.pass_over(["p-1"])
        self.assertEqual(result["sessions"][0]["total"], 0)
        self.assertTrue(result["complete"], result["reasons"])

    def test_a_session_with_no_user_message_stays_incomplete(self):
        """B10: a log with no user message at all is never complete."""
        self.capture([ended(0)])
        self.close()
        result = self.pass_over([])
        self.assertFalse(result["complete"])

    def test_a_lane_input_that_is_not_an_object_refuses(self):
        self.capture([prompt("m-1")])
        self.close()
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.evidence_pass(
                self.control, [{"session": SESSION, "trace": self.trace}],
                ["not an object"])
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_a_session_without_an_id_refuses(self):
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.evidence_pass(self.control, [{"trace": self.trace}])
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_the_pass_reports_the_newest_count(self):
        self.capture([prompt("m-1")])
        self.close(at="1970-01-01T00:00:01.000000")
        self.close(at="1970-01-01T00:00:02.000000")
        result = self.pass_over(["m-1"])
        self.assertEqual(result["counts"][SESSION]["at"],
                         "1970-01-01T00:00:02.000000")


class Store(_Registered):
    def test_a_control_store_that_is_not_a_control_store_refuses(self):
        self.log([prompt("m-1")])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.evidence_pass(
                self.tconn, [{"session": SESSION, "trace": self.trace}])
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
        result = self.import_session()
        self.assertEqual([one["sid"] for one in result["imported"]], [SESSION])
        self.assertTrue(owner_input.record_prompt(
            self.tconn, "p-gov-1", SESSION, "run the tests", "prompt",
            at="1970-01-01T00:00:00")["prompt_id"])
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

        done = self.pass_over(["p-gov-1", "m-own-1", "m-sib-1"])
        self.assertTrue(done["complete"], done["reasons"])
        self.assertTrue(done["sessions"][0]["coverage_complete"])


if __name__ == "__main__":
    unittest.main()
