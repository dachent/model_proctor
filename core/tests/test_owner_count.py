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
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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
import sweeper  # noqa: E402

SESSION = "00000000-1111-2222-3333-444444444444"
LANE = ">> s1/ledger"
CORPUS = ROOT / "harnesses" / "kimi-code" / "replay" / "behaviour"


def clean(path):
    """STO-4's screener: `close_session`/`copy_to_custody` now require one.

    A close that is not screened is refused (`scan_required`), so every place
    this file closes a session names a stand-in that answers clean; the scenes
    that show the refusal and the hit pass their own.
    """
    return {"state": "clean"}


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


def ended(turn=0, reason="completed", at=2500, steps=None):
    record = {"type": "turn.ended", "agentId": "main", "turnId": turn,
              "reason": reason, "time": at}
    if steps is not None:
        record["steps"] = steps
    return record


def write_log(path, records, newline="\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(records, bytes):
        path.write_bytes(records)
        return path
    path.write_text("".join(json.dumps(record) + newline for record in records),
                    encoding="utf-8")
    return path


def write_custody_stray(root, body):
    """A custody file under `root`/<session>, named by its own hash."""
    path = (Path(root) / SESSION /
            ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
    os.makedirs(sweeper.extended_path(path.parent), exist_ok=True)
    with open(sweeper.extended_path(path), "wb") as stream:
        stream.write(body)
    return path


def _make_junction(link, target):
    if os.name != "nt":
        return False
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    return result.returncode == 0


def _hold(case, path):
    """Hold `path` open with share mode 0, released by the caller after its assertion."""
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

    def capture(self, records, owners=(), session=SESSION, **kwargs):
        return owner_input.capture(self.tconn, session, self.log(records),
                                   owners=owners, **kwargs)

    def stored(self, session=SESSION):
        return {row["message_id"]: row["text_hash"] for row in self.tconn.execute(
            "SELECT message_id, text_hash FROM owner_messages "
            "WHERE session_id=?", (session,))}

    def close(self, records=None, **kwargs):
        if records is not None:
            self.log(records)
        kwargs.setdefault("screen", clean)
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

    def test_the_half_last_line_is_reported_beside_the_count(self):
        """Point 3: half_ok reads to the last full line and names what it left."""
        self.log_path.write_text(json.dumps(prompt("m-1")) + "\n" +
                                 '{"type": "turn.pro', encoding="utf-8")
        info = owner_count.read_log(self.log_path, half_ok=True)
        self.assertEqual(info["count"], 1)
        self.assertEqual(info["half_last_line"],
                         hashlib.sha256(b'{"type": "turn.pro').hexdigest())
        self.assertEqual(info["problems"], [])

    def test_a_bom_and_one_full_line_are_one_record(self):
        """Point 3: the BOM is stripped before the bytes rule."""
        self.log_path.write_bytes(b"\xef\xbb\xbf"
                                  + json.dumps(prompt("m-1")).encode())
        info = owner_count.read_log(self.log_path, half_ok=True)
        self.assertEqual(info["count"], 1)
        self.assertEqual(info["half_last_line"], "")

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
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(self.log_path)
        self.assertEqual(caught.exception.code, "log_locked")
        hold()

    def test_every_entry_of_prompt_ids_counts(self):
        """B1/R3: a steer delivered under two ids is two ids, not one."""
        record = {"type": "prompt.steered",
                  "promptIds": ["m-2", "m-3"],
                  "content": [{"type": "text", "text": "both"}], "time": 1100}
        records = self.log([record])
        info = owner_count.read_log(records)
        self.assertEqual(sorted(info["ids"]), ["m-2", "m-3"])
        self.assertEqual(info["count"], 2)
        captured = owner_input.capture(self.tconn, SESSION, records)
        self.assertEqual(sorted(captured["added"]), ["m-2", "m-3"],
                         "the capture stores one row per id")

    def test_an_unknown_type_with_a_message_field_is_named(self):
        """B1/lead r5: the scan is the top, `message` and `event` (F5)."""
        cases = [
            {"type": "prompt.submitted", "promptId": "m-2", "role": "user",
             "input": [{"type": "text", "text": "secret order"}], "time": 1100},
            {"role": "user", "id": "m-2", "content": "x", "time": 1100},
            {"type": "session.updated", "message": appended("m-2")["message"],
             "time": 1100},
        ]
        for record in cases:
            with self.subTest(record.get("type")):
                records = self.log([prompt("m-1"), record])
                info = owner_count.read_log(records)
                self.assertEqual([item["position"] for item in
                                  info["problems"]], [2])
                self.assertEqual(info["problems"][0]["reason"], "unknown-shape")
                self.assertEqual(info["problems"][0]["type"],
                                 str(record.get("type")))
                self.assertEqual(info["count"], 1, "m-1 is still counted")
                self.assertFalse(owner_count.compare(info, {"m-1"})["match"])
                captured = owner_input.capture(self.tconn, SESSION, records)
                self.assertEqual([item["reason"] for item in
                                  captured["problems"]], ["unknown-shape"],
                                 "the capture names the same record")

    def test_a_tool_call_argument_is_never_looked_into(self):
        """F5: `event.args` may contain any word, and none of it is a message."""
        record = {"type": "context.append_loop_event",
                  "event": {"type": "tool.call", "args": {"role": "user",
                                                          "id": "m-2"}},
                  "time": 1100}
        info = owner_count.read_log(self.log([record]))
        self.assertEqual(info["problems"], [])
        self.assertEqual(info["count"], 0)

    def test_every_message_field_must_be_exempt_and_event_message_counts(self):
        """Lead r6: the exemption sees all fields, and `event.message` is read."""
        user = {"id": "m-2", "role": "user", "origin": {"kind": "user"},
                "content": [{"type": "text", "text": "stop"}]}
        bad = [
            {"type": "prompt.completed", "promptId": "m-1", "message": user},
            {"type": "prompt.completed", "promptId": "m-1",
             "origin": {"kind": "user"}, "input": []},
            {"type": "context.append_loop_event",
             "event": {"type": "message", "message": user}},
        ]
        for record in bad:
            with self.subTest(record.get("type")):
                records = self.log([prompt("m-1"), record])
                counted = owner_count.read_log(records)
                self.assertEqual([item["reason"] for item in
                                  counted["problems"]], ["unknown-shape"])
                log = host_log.read(records, final=True)
                self.assertEqual([item["reason"] for item in log.problems],
                                 ["unknown-shape"])
                captured = owner_input.capture(self.tconn, SESSION, records)
                self.assertEqual([item["reason"] for item in
                                  captured["problems"]], ["unknown-shape"])
        honest = {"type": "context.append_loop_event",
                  "event": {"type": "step.end", "messageId": "m-1"},
                  "time": 1100}
        records = self.log([prompt("m-1"), honest])
        self.assertEqual(owner_count.read_log(records)["problems"], [])
        self.assertEqual(host_log.read(records, final=True).problems, [])

    def test_a_companion_record_is_exempt_only_for_its_named_field(self):
        """R2: prompt.completed may carry promptId; with a role it is unknown."""
        ok = {"type": "prompt.completed", "promptId": "m-1", "time": 1100}
        info = owner_count.read_log(self.log([ok]))
        self.assertEqual(info["problems"], [])
        bad = {"type": "prompt.completed", "promptId": "m-1", "role": "user",
               "time": 1100}
        records = self.log([bad])
        info = owner_count.read_log(records)
        self.assertEqual(info["problems"][0]["reason"], "unknown-shape")
        captured = owner_input.capture(self.tconn, SESSION, records)
        self.assertEqual([item["reason"] for item in captured["problems"]],
                         ["unknown-shape"])

    def test_an_append_with_no_role_is_named(self):
        record = appended("m-2")
        del record["message"]["role"]
        info = owner_count.read_log(self.log([record]))
        self.assertEqual(info["problems"][0]["position"], 1)
        self.assertEqual(info["problems"][0]["reason"], "missing-role")

    def test_an_append_without_a_message_object_is_named_not_refused(self):
        """S5: only the file refuses; a record is a named problem."""
        info = owner_count.read_log(self.log([{"type": "context.append_message",
                                               "message": [], "time": 1}]))
        self.assertEqual(info["problems"][0]["reason"], "no-message-object")
        self.assertEqual(info["count"], 0)

    def test_each_bad_record_is_named_and_the_count_goes_on(self):
        """S5: every row of the review's section 5, in the counter's own walk."""
        bad = [
            {**prompt("task:z", origin="task"), "input": 5},
            {"type": "context.append_message", "message": [1]},
            {"type": "context.append_message", "message": "x"},
            {"type": ["x"], "promptId": "q"},
            {**ended(3, at=2500), "reason": {"a": 1}},
            {**prompt("m-9"), "agentId": {"a": 1}},
            prompt("m-\ud800"),
            {**prompt("m-9"), "turnId": 10 ** 30},
            {**ended(3, at=2500), "steps": 10 ** 30},
            {"type": "context.append_loop_event", "event": "x"},
            {**prompt("m-9"), "origin": {"kind": ["user"]}},
        ]
        for record in bad:
            with self.subTest(str(record.get("type"))):
                info = owner_count.read_log(
                    self.log([prompt("m-1", at=1000), record,
                              prompt("m-2", at=3000)]))
                self.assertIn("m-1", info["ids"])
                self.assertIn("m-2", info["ids"])
                for problem in info["problems"]:
                    self.assertEqual(set(problem),
                                     {"position", "type", "reason",
                                      "line_hash"})

    def test_a_pending_id_does_not_hide_the_other_ids_of_the_steer(self):
        """S2: a task id waiting for its notice never hides its siblings."""
        mixed = {"type": "prompt.steered", "messageId": "task:a",
                 "promptIds": ["task:a", "m-2"],
                 "content": [{"type": "text", "text": "both"}], "time": 1100}
        info = owner_count.read_log(self.log([mixed]))
        self.assertEqual([item["reason"] for item in info["pending"]],
                         ["pending-notice"])
        self.assertEqual(sorted(info["ids"]), ["m-2"], "m-2 is still counted")
        final = owner_count.read_log(self.log([mixed]), final=True)
        self.assertEqual(sorted(final["ids"]), ["m-2", "task:a"])

    def test_the_replay_corpus_adds_no_unknown_shape(self):
        """B1/F1-F7: every shape the corpus holds is one the counter knows."""
        wire = {"turn_prompt": {"type": "turn.prompt", "promptId": "c-1",
                                "input": [{"type": "text", "text": "x"}],
                                "origin": {"kind": "user"}, "time": 1000},
                "prompt_steered": {"type": "prompt.steered",
                                   "messageId": "c-2",
                                   "content": [{"type": "text", "text": "y"}],
                                   "time": 1100},
                "owner_input": {"type": "context.append_message",
                                "message": {"role": "user", "id": "c-3",
                                            "content": [{"type": "text",
                                                         "text": "z"}],
                                            "origin": {"kind": "user"}},
                                "time": 1200},
                "tool_call": {"type": "context.append_loop_event",
                              "event": {"type": "tool.call", "name": "bash",
                                        "args": {"role": "user", "id": "x"}},
                              "time": 1300},
                "tool_result": {"type": "context.append_loop_event",
                                "event": {"type": "tool.result",
                                          "content": "ok"}, "time": 1400},
                "agent_text": {"type": "context.append_loop_event",
                               "event": {"type": "content.part",
                                         "part": {"type": "text", "text": "a"}},
                               "time": 1500},
                "turn_ended": {"type": "turn.ended", "turnId": 0,
                               "reason": "completed", "time": 1600},
                "turn_cancel": {"type": "turn.cancel", "turnId": 0,
                                "time": 1700},
                "prompt_aborted": {"type": "prompt.aborted", "time": 1800},
                "interruption_recorded": {"type": "interruptionReminder.recorded",
                                          "turnId": 0, "time": 1900},
                "prompt_removed": {"type": "prompt.removed", "time": 2000},
                "hook_summary": {"type": "hook.summary", "time": 2100},
                "owner_queued": {"type": "prompt.queued", "time": 2200}}
        seen = set()
        for path in sorted(CORPUS.glob("*.json")):
            for event in json.loads(path.read_text(encoding="utf-8")).get(
                    "events", []):
                seen.add(event.get("type"))
        self.assertEqual(sorted(seen - set(wire)), [],
                         "a corpus type with no wire record here")
        for name, record in sorted(wire.items()):
            with self.subTest(name):
                info = owner_count.read_log(self.log([record]))
                self.assertEqual(info["problems"], [])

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

    def test_a_pending_notice_is_pending_not_a_mismatch(self):
        """F2/rule 4: growing, the steer waits; final, it is a message."""
        records = self.log([prompt("m-1", at=1000),
                            steer("task:abc", "job finished", at=1100)])
        growing = owner_count.read_log(records)
        self.assertEqual([item["reason"] for item in growing["pending"]],
                         ["pending-notice"])
        self.assertEqual(growing["ids"], {"m-1": growing["ids"]["m-1"]})
        self.assertTrue(owner_count.compare(
            growing, {"m-1": growing["ids"]["m-1"][0]})["match"])
        final = owner_count.read_log(records, final=True)
        self.assertEqual(sorted(final["ids"]), ["m-1", "task:abc"])

    def test_a_notice_with_other_text_does_not_make_the_steer_pending(self):
        """R4: the notice's id with other text is a message, even while growing."""
        notice = prompt("task:abc", "job finished", origin="task", at=900)
        records = self.log([notice, steer("task:abc", "delete the branch",
                                         at=1000)])
        growing = owner_count.read_log(records)
        self.assertEqual(growing["pending"], [])
        self.assertEqual(sorted(growing["ids"]), ["task:abc"])

    def test_a_task_id_steer_with_the_host_notice_does_not_count(self):
        notice = prompt("task:abc", "job finished", origin="task", at=900)
        info = owner_count.read_log(
            self.log([notice, steer("task:abc", "job finished", at=1000)]))
        self.assertEqual(info["count"], 0)

    def test_a_skill_activation_is_counted_as_a_host_activation(self):
        record = {**prompt("m-2", "/ship", at=1100),
                  "origin": {"kind": "skill_activation", "trigger": "user-slash"}}
        info = owner_count.read_log(self.log([prompt("m-1"), record]))
        self.assertEqual(info["host_activation"], 1)
        self.assertEqual(info["count"], 1)


class Facts(_Registered):
    """One honest log in the shape of the measured facts F1..F7."""

    def honest_log(self):
        text = [{"type": "text", "text": "run the tests"}]
        notice = [{"type": "text", "text": "job finished"}]
        return [
            # F1: a person's prompt, written twice with one id and one text.
            {"type": "metadata", "time": 1},
            {"type": "turn.prompt", "agentId": "main", "promptId": "m-1",
             "input": text, "origin": {"kind": "user"}, "trigger": "normal",
             "turnId": 0, "time": 1000},
            {"type": "context.append_message", "agentId": "main", "time": 1001,
             "message": {"role": "user", "id": "m-1", "origin": {"kind": "user"},
                         "content": text}},
            # F2: a host notice: steer + prompt (task) + append (task).
            {"type": "prompt.steered", "agentId": "main", "messageId": "task:a-1",
             "promptIds": ["task:a-1"], "content": notice, "time": 1100},
            {"type": "turn.prompt", "agentId": "main", "promptId": "task:a-1",
             "input": notice, "origin": {"kind": "task"}, "trigger": "notify",
             "turnId": 1, "time": 1101},
            {"type": "context.append_message", "agentId": "main", "time": 1102,
             "message": {"role": "user", "id": "task:a-1",
                         "origin": {"kind": "task"}, "content": notice}},
            # F3/F4: a steer of one id with the host's two fields; an injection
            # with no id; a cron_job prompt with an id.
            {"type": "prompt.steered", "agentId": "main", "messageId": "m-2",
             "promptIds": ["m-2"], "content": [{"type": "text",
                                                "text": "stop"}], "time": 1200},
            {"type": "context.append_message", "agentId": "main", "time": 1201,
             "message": {"role": "user", "origin": {"kind": "injection"},
                         "content": [{"type": "text", "text": "<reminder/>"}]}},
            {"type": "turn.prompt", "agentId": "main", "promptId": "m-3",
             "input": [{"type": "text", "text": "nightly"}],
             "origin": {"kind": "cron_job"}, "trigger": "normal",
             "turnId": 2, "time": 1300},
            {"type": "context.append_message", "agentId": "main", "time": 1301,
             "message": {"role": "user", "id": "m-3",
                         "origin": {"kind": "cron_job"},
                         "content": [{"type": "text", "text": "nightly"}]}},
            # F5: the two honest companions, and a tool call full of words.
            {"type": "prompt.completed", "promptId": "m-1", "time": 1400},
            {"type": "context.append_loop_event", "time": 1401,
             "event": {"type": "step.end", "messageId": "m-1"}},
            {"type": "context.append_loop_event", "time": 1402,
             "event": {"type": "tool.call", "name": "bash",
                       "args": {"role": "user", "id": "x", "content": "y"},
                       "display": {"content": "z"}}},
            {"type": "context.append_loop_event", "time": 1403,
             "event": {"type": "tool.result", "content": "ok"}},
            {"type": "context.append_loop_event", "time": 1404,
             "event": {"type": "content.part",
                       "part": {"type": "text", "text": "a"}}},
            # F6: text parts only, `meta` beside them, an integer time.
            {"type": "context.append_message", "agentId": "main", "time": 1500,
             "message": {"role": "user", "id": "m-4",
                         "origin": {"kind": "user"}, "meta": {"x": 1},
                         "content": [{"type": "text", "text": "with meta"}]}},
            {"type": "turn.ended", "turnId": 0, "reason": "completed",
             "steps": 3, "time": 1700},
        ]

    def test_the_older_format_is_a_message_with_no_id(self):
        """F7/R1: `turn.steer` and a prompt without an id are named, not lost."""
        records = self.log([{"type": "turn.prompt", "promptId": "m-1",
                             "input": [{"type": "text", "text": "a"}],
                             "origin": {"kind": "user"}, "time": 1000},
                            {"type": "turn.steer", "agentId": "main",
                             "input": [{"type": "text", "text": "b"}],
                             "origin": {"kind": "user"}, "time": 1100},
                            {"type": "turn.prompt", "agentId": "main",
                             "input": [{"type": "text", "text": "c"}],
                             "time": 1200}])
        result = owner_input.capture(self.tconn, SESSION, records)
        self.assertEqual(result["added"], ["m-1"])
        self.assertEqual(len(result["without_id"]), 2)
        counted = owner_count.read_log(records, final=True)
        self.assertEqual(sorted(counted["ids"]), ["m-1"])
        self.assertEqual(len(counted["without_id"]), 2)
        self.assertFalse(owner_count.compare(counted, self.stored())["match"])

    def test_the_honest_log_reads_with_no_problem(self):
        records = self.log(self.honest_log())
        log = host_log.read(records, final=True)
        self.assertEqual(log.problems, [])
        self.assertEqual(sorted({one for msg in log.messages for one in msg.ids}),
                         ["m-1", "m-2", "m-4"])
        self.assertEqual(len([msg for msg in log.messages if not msg.ids]), 0,
                         "the measured shape writes every message with an id")
        counted = owner_count.read_log(records, final=True)
        self.assertEqual(counted["problems"], [])
        self.assertEqual(sorted(counted["ids"]), ["m-1", "m-2", "m-4"])
        self.assertEqual(len(counted["without_id"]), 0)

    def test_the_honest_log_captures_counts_and_passes(self):
        records = self.honest_log()
        result = owner_input.capture(self.tconn, SESSION, self.log(records))
        self.assertEqual(result["problems"], [])
        self.assertEqual(sorted(self.stored()), ["m-1", "m-2", "m-4"])
        self.assertEqual(len(result["without_id"]), 0)
        closed = self.close()
        self.assertTrue(closed["comparison"]["match"],
                        closed["comparison"])
        done = self.pass_over(["m-1", "m-2", "m-4"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_an_open_turn_is_open(self):
        """S5: a turn with no end says so; the outcome is `open`, not None."""
        self.capture([prompt("m-1", turn=0, at=1000)])
        turn = dict(self.tconn.execute(
            "SELECT * FROM turns WHERE turn_id='0'").fetchone())
        self.assertEqual(turn["outcome"], "open")
        self.assertIsNone(turn["closed_at"])

    def test_a_turn_known_only_from_its_end_keeps_its_outcome(self):
        self.capture([{**ended(2, "cancelled", at=2000, steps=4)}])
        turn = dict(self.tconn.execute(
            "SELECT * FROM turns WHERE turn_id='2'").fetchone())
        self.assertEqual(turn["outcome"], "cancelled")
        self.assertEqual(turn["steps"], 4)
        self.assertIsNone(turn["opened_at"])
        self.assertIsNotNone(turn["closed_at"])

    def test_the_turns_are_read_with_their_outcome_steps_and_close(self):
        self.capture([prompt("m-1", turn=0, at=1000)])
        turn = dict(self.tconn.execute(
            "SELECT * FROM turns WHERE turn_id='0'").fetchone())
        self.assertIsNotNone(turn["opened_at"])
        self.assertIsNone(turn["closed_at"], "the turn is still open")
        self.capture([prompt("m-1", turn=0, at=1000),
                      ended(0, "completed", at=2000, steps=3)])
        turn = dict(self.tconn.execute(
            "SELECT * FROM turns WHERE turn_id='0'").fetchone())
        self.assertEqual(turn["outcome"], "completed")
        self.assertEqual(turn["steps"], 3)
        self.assertIsNotNone(turn["closed_at"], "the second capture closes it")

    def test_the_repo_wire_fixtures_through_both_readers(self):
        """Both readers, one log at a time: the same ids, or a named problem."""
        folders = [ROOT / "harnesses" / "kimi-code" / "wirewatch" / "tests" /
                   "fixtures" / "wire", ROOT / "evals" / "fixtures" / "wire"]
        files = sorted(path for folder in folders for path in folder.glob("*.jsonl"))
        self.assertGreater(len(files), 3)
        for path in files:
            with self.subTest(path.name):
                try:
                    log = host_log.read(path, final=True)
                    from_host = sorted(one for msg in log.messages
                                       for one in msg.ids)
                    host_problems = len(log.problems)
                except host_log.LogRefused as exc:
                    self.assertEqual(exc.code, "log_unreadable")
                    continue
                counted = owner_count.read_log(path, final=True)
                self.assertEqual(sorted(counted["ids"]), from_host,
                                 "the two readers disagree on the ids")
                self.assertEqual(len(counted["without_id"]),
                                 len([msg for msg in log.messages
                                      if not msg.ids]))
                self.assertEqual(len(counted["problems"]), host_problems,
                                 "the two readers disagree on the problems")

    def test_a_text_time_is_named_not_refused(self):
        path = ROOT / "evals" / "fixtures" / "wire" / "sample-wire.jsonl"
        counted = owner_count.read_log(path, final=True)
        reasons = [item["reason"] for item in counted["problems"]]
        self.assertIn("malformed-time", reasons)
        log = host_log.read(path, final=True)
        self.assertIn("malformed-time",
                      [item["reason"] for item in log.problems])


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
        original = host_log.read

        def drop(path, **kwargs):
            log = original(path, **kwargs)
            log.messages = [item for item in log.messages
                            if "m-2" not in item.ids]
            return log
        host_log.read = drop
        try:
            owner_input.capture(second, SESSION, self.log_path)
        finally:
            host_log.read = original
        stored = {row["message_id"]: row["text_hash"] for row in second.execute(
            "SELECT message_id, text_hash FROM owner_messages")}
        comparison = owner_count.compare(owner_count.read_log(self.log_path),
                                         stored)
        self.assertFalse(comparison["match"])
        self.assertEqual(comparison["missing_in_store"], ["m-2"])


class Custody(_Registered):
    def test_the_copy_is_named_by_its_digest_and_hashed(self):
        self.log([prompt("m-1")])
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody, screen=clean)
        second = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                             self.custody, screen=clean)
        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertIn(first["sha256"], Path(first["path"]).name)
        self.assertEqual(first["sha256"],
                         hashlib.sha256(Path(first["path"]).read_bytes()
                                        ).hexdigest())
        self.assertEqual(len(self.copies()), 1)

    def test_a_file_that_appears_beside_the_place_is_never_overwritten(self):
        """r39 (STO-3#0, audit-jb16 a): the place cannot clobber evidence.

        A file that appears at the digest's own name after the copy's checks is
        the race the old `os.replace` lost: the damaged bytes were replaced
        silently. The place links instead of replacing, reads what is there and
        refuses when it is not those bytes -- and the file stays byte for byte.
        """
        self.log([prompt("m-1")])
        real = owner_count._place
        planted = {}

        def racing(staging, destination, *args):
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"damaged evidence, not this close's bytes")
            planted["path"] = destination
            planted["bytes"] = destination.read_bytes()
            return real(staging, destination, *args)

        owner_count._place = racing
        try:
            with self.assertRaises(owner_count.CountRefused) as caught:
                owner_count.copy_to_custody(self.control, SESSION,
                                            self.log_path, self.custody,
                                            screen=clean)
        finally:
            owner_count._place = real
        self.assertEqual(caught.exception.code, "custody_copy_exists",
                         str(caught.exception))
        self.assertEqual(planted["path"].read_bytes(), planted["bytes"],
                         "the file that was there was overwritten")
        self.assertEqual(self.copies(), [], "a refused place keeps no copy row")
        # the staged copy goes, as after every refusal
        left = [one for one in (self.custody / ".staging").glob("*")
                if not one.name.endswith(".lock")]
        self.assertEqual(left, [], left)

    def test_the_same_bytes_twice_are_the_same_copy_and_place_nothing(self):
        self.log([prompt("m-1")])
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody, screen=clean)
        with open(first["path"], "rb") as stream:
            before = stream.read()
        second = owner_count.copy_to_custody(self.control, SESSION,
                                             self.log_path, self.custody,
                                             screen=clean)
        self.assertTrue(second["reused"])
        with open(first["path"], "rb") as stream:
            self.assertEqual(stream.read(), before)

    def test_a_log_that_changes_while_it_is_copied_is_named(self):
        self.log([prompt("m-1"), prompt("m-2", at=1100)])

        def reader(path):
            before = Path(path).read_bytes()
            with open(path, "ab") as stream:
                stream.write(b'{"type": "turn.prompt", "promptId": "m-3"}\n')
            return before

        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody, reader=reader,
                                        screen=clean)
        self.assertEqual(caught.exception.code, "log_changed_during_copy")
        self.assertEqual(self.copies(), [])

    def test_a_rewritten_log_is_named_and_both_copies_stay(self):
        """B7/R7: the closed copy must be a prefix of the new bytes."""
        first_line = [prompt("m-1", at=1000)]
        self.close(first_line)
        first = self.copies()[0]
        second = self.close(first_line + [prompt("m-2", at=1100)])
        self.assertFalse(second["copy"]["reused"], "a grown log is a new copy")
        # The new bytes keep the first line and change the second: they are an
        # extension of the OLDEST copy, not of the closed one, and that is a
        # rewrite.
        self.log(first_line + [prompt("m-9", at=1200)])
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_rewritten")
        self.assertTrue(Path(first["path"]).is_file())
        self.assertTrue(Path(second["copy"]["path"]).is_file())
        self.assertEqual(len(list((self.custody / SESSION).glob("main.jsonl.*"))),
                         3, "the new bytes are kept beside the old copies")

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
                                           self.custody, screen=clean)
        self.assertTrue(Path(first["path"]).is_file())
        self.assertTrue((folder / ".tmp-deadbeef").is_file())

    def test_a_partial_file_at_a_plain_name_does_not_block(self):
        self.log([prompt("m-1")])
        folder = self.custody / SESSION
        folder.mkdir(parents=True)
        (folder / "main.jsonl").write_bytes(b"twenty bytes, half a")
        first = owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                           self.custody, screen=clean)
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
                                        self.custody, screen=clean)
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
                                        self.custody, screen=clean)
        self.assertEqual(caught.exception.code, "custody_copy_exists")
        self.assertEqual(destination.read_bytes(), b"someone else's copy")

    def test_a_locked_log_is_lock_held(self):
        self.log([prompt("m-1")])
        hold = _hold(self, self.log_path)
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody, screen=clean)
        self.assertEqual(caught.exception.code, "log_locked")
        hold()

    def test_the_same_bytes_under_another_custody_root_are_refused(self):
        """One copy of one byte string has one row (under the folder in force)."""
        self.log([prompt("m-1")])
        info = owner_count.read_log(self.log_path)
        destination = self.custody / SESSION / ("main.jsonl.%s" % info["sha256"])
        self.control.execute(
            "INSERT INTO host_log_copies(id, sid, path, sha256, bytes, copied_at, "
            "role_counts) VALUES(?, ?, ?, ?, ?, ?, NULL)",
            ("copy:%s:%s" % (SESSION, info["sha256"]), SESSION, str(destination),
             info["sha256"], 1, "1970-01-01T00:00:00.000000"))
        self.control.commit()
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody, screen=clean)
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
    def test_a_steer_of_two_ids_is_two_messages_in_the_pass(self):
        """R3: only m-2 covered leaves m-3 uncovered."""
        record = {"type": "prompt.steered", "promptIds": ["m-2", "m-3"],
                  "messageId": "m-2",
                  "content": [{"type": "text", "text": "both"}], "time": 1100}
        self.capture([record])
        self.close()
        result = self.pass_over(["m-2"])
        self.assertFalse(result["complete"])
        self.assertEqual([item["id"] for item in
                          result["sessions"][0]["uncovered"]], ["m-3"])

    def test_a_message_captured_after_the_count_is_stale_by_name(self):
        """B6: the pass compares now, and names the message the copy lacks."""
        self.capture([prompt("m-1", at=1000)])
        self.close()
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=2000)])
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertTrue(any("'m-2'" in reason for reason in result["reasons"]),
                        result["reasons"])

    def test_a_late_notice_is_only_for_task_ids(self):
        """S2/small: a host notice of a person's id never excuses it."""
        a = 1700000000000
        self.capture([prompt("m-1", at=a), steer("m-2", "two", at=a + 5)],
                     final=True)
        resumed = [prompt("m-1", at=a), steer("m-2", "two", at=a + 5),
                   prompt("m-2", "two", origin="task", at=a + 10)]
        result = self.capture(resumed)
        self.assertEqual(result["late_notices"], [])
        comparison = owner_count.compare(
            owner_count.read_log(self.log_path, final=True), self.stored())
        self.assertEqual(comparison["late_notices"], [])
        self.assertEqual(comparison["missing_in_log"], ["m-2"])

    def test_a_late_notice_needs_the_same_hash(self):
        """n3: the id alone never excuses a stored row."""
        a = 1700000000000
        self.capture([prompt("m-1", at=a), steer("task:a", "done", at=a + 5)],
                     final=True)
        resumed = [prompt("m-1", at=a), steer("task:a", "other", at=a + 5),
                   prompt("task:a", "other", origin="task", at=a + 10)]
        info = owner_count.read_log(self.log(resumed), final=True)
        comparison = owner_count.compare(info, self.stored())
        self.assertEqual(comparison["late_notices"], [])
        self.assertEqual(comparison["missing_in_log"], ["task:a"])
        self.assertFalse(comparison["match"])

    def test_the_half_line_rule_is_on_bytes_before_decoding(self):
        """V2: a cut inside a multi-byte character is an ordinary half line."""
        hello = json.dumps(prompt("m-1", at=1000)) + "\n"
        hebrew = json.dumps(prompt("m-2", "\u05e9\u05dc\u05d5\u05dd", at=2000),
                            ensure_ascii=False).encode("utf-8")
        cut = hebrew[:hebrew.index("\u05dc".encode("utf-8")) + 1]
        self.log_path.write_bytes(hello.encode("utf-8") + hebrew + b"\n" + cut)
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.read_log(self.log_path)
        self.assertEqual(caught.exception.code, "log_unreadable")
        info = owner_count.read_log(self.log_path, half_ok=True)
        self.assertEqual(sorted(info["ids"]), ["m-1", "m-2"])
        log = host_log.read(self.log_path, half_ok=True)
        self.assertEqual(sorted({one for message in log.messages
                                 for one in message.ids}), ["m-1", "m-2"])

    def test_a_file_of_only_a_half_first_line_is_zero_messages(self):
        """V2: a file whose only line is half has zero messages, not a refusal."""
        self.log_path.write_bytes(b'{"type": "tur')
        info = owner_count.read_log(self.log_path, half_ok=True)
        self.assertEqual(info["count"], 0)
        self.assertEqual(info["records"], 0)
        log = host_log.read(self.log_path, half_ok=True)
        self.assertEqual(log.messages, [])

    def test_a_deeply_nested_record_is_named_in_both_readers(self):
        """small: too deep a JSON is a problem of that record, not a crash."""
        line = '{"type": "x", "a": ' + "[" * 5000 + "]" * 5000 + "}"
        self.log_path.write_bytes(
            (json.dumps(prompt("m-1", at=1000)) + "\n" + line + "\n"
             + json.dumps(prompt("m-2", at=3000)) + "\n").encode("utf-8"))
        counted = owner_count.read_log(self.log_path)
        self.assertEqual([item["position"] for item in counted["problems"]], [2])
        self.assertEqual(counted["problems"][0]["reason"], "unreadable-json")
        self.assertEqual(sorted(counted["ids"]), ["m-1", "m-2"])
        log = host_log.read(self.log_path)
        self.assertEqual([item["position"] for item in log.problems], [2])
        self.assertEqual([item["reason"] for item in log.problems],
                         ["unreadable-json"])
        self.assertEqual(sorted({one for message in log.messages
                                 for one in message.ids}),
                         ["m-1", "m-2"])

    def test_the_counter_names_a_record_whose_reading_raises(self):
        """n7: the counter's guard names an exception, it never swallows it."""
        original = owner_count._classify

        def boom(position, record, notices, final):
            if position == 2:
                raise RuntimeError("injected")
            return original(position, record, notices, final)
        owner_count._classify = boom
        try:
            info = owner_count.read_log(
                self.log([prompt("m-1", at=1000), prompt("m-2", at=1500),
                          prompt("m-3", at=3000)]))
        finally:
            owner_count._classify = original
        self.assertEqual([item["reason"] for item in info["problems"]],
                         ["unreadable-runtimeerror"])
        self.assertEqual(sorted(info["ids"]), ["m-1", "m-3"])

    def test_a_session_without_a_close_is_unfinished_never_zero(self):
        self.capture([prompt("m-1")])
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("never closed", " ".join(result["reasons"]))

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

    def test_a_double_alone_makes_the_comparison_a_mismatch(self):
        record = {"type": "prompt.steered", "messageId": "m-2",
                  "promptIds": ["m-2"], "content": [{"type": "text", "text": "a"}],
                  "time": 1100}
        again = {"type": "prompt.steered", "messageId": "m-2",
                 "promptIds": ["m-2"], "content": [{"type": "text", "text": "b"}],
                 "time": 1200}
        info = owner_count.read_log(self.log([record, again]), final=True)
        self.assertEqual(info["doubles"], ["m-2"])
        comparison = owner_count.compare(info, {"m-2": info["ids"]["m-2"][0]})
        self.assertEqual(comparison["double"], ["m-2"])
        self.assertFalse(comparison["match"])

    def test_the_pass_uses_the_last_closed_copy(self):
        """R7/T1: the pass compares the copy the last close closed."""
        self.capture([prompt("m-1", at=1000)])
        self.close(at="1970-01-01T00:00:01.000000")
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=2000)])
        self.close(at="1970-01-01T00:00:02.000000")
        result = self.pass_over(["m-1", "m-2"])
        self.assertTrue(result["complete"], result["reasons"])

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
        self.close()
        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace,
              "unread": [{"id": "m-2",
                          "reason": "the lane's input file ends before it"}]}],
            [{"session": SESSION, "lane": LANE, "ids": ["m-1"]}])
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
                                  at="1970-01-01T00:00:00+00:00")
        self.log([prompt("p-1", "go", at=1000)])
        owner_input.capture(self.tconn, SESSION, self.log_path)
        owner_count.close_session(self.control, self.tconn, SESSION,
                                  self.log_path, self.custody, screen=clean)
        owner_count.close_session(self.control, other_conn, other,
                                  self.log_path, self.custody, screen=clean)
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
        """B10: total 0 is complete when every user message is a governor prompt.

        The governor's record is `control.db`'s prompt event — the one a real run
        writes before the send — and the trace row is that record's output; both
        are here, as a real close leaves them (the fix for review-5 T-2).
        """
        import ledger
        owner_input.record_prompt(self.tconn, "p-1", SESSION, "go", "prompt",
                                  at="1970-01-01T00:00:00+00:00")
        store = ledger.Ledger(conn=self.control)
        store.append(self.control, ifc.Event(
            event_id="prompt:%s:p-1" % LANE, kind="note",
            entity_type="prompt", entity_id=LANE,
            at="1970-01-01T00:00:00Z",
            payload={"sid": SESSION, "prompt_id": "p-1", "kind": "start",
                     "at": "1970-01-01T00:00:00Z", "state": "sent",
                     "text_sha256": sha("go")}),
            store.current_revision(self.control, "prompt", LANE))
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

    def test_a_custody_copy_with_a_problem_is_incomplete(self):
        """S6 in the pass: a bad record in the copy is named, never zero."""
        self.capture([prompt("m-1", at=1000)])
        self.log([prompt("m-1", at=1000),
                  {"type": "new.input", "role": "user", "promptId": "m-7",
                   "time": 1500}])
        self.close()
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("bad record", " ".join(result["reasons"]))

    def test_a_late_notice_keeps_the_row_and_the_pass_leaves_it_out(self):
        """S2: a task steer stored at the close, whose notice comes after a
        resume: an event says so, the row stays, count and pass name it."""
        a = 1700000000000
        stored = [prompt("m-1", at=a), steer("task:a", "done", at=a + 10)]
        self.capture(stored)
        self.close(stored)                       # final: task:a is a message
        self.assertEqual(self.counts()[-1]["mismatch"], 1,
                         "the store does not hold it yet")
        self.capture(stored, final=True)
        self.assertIn("task:a", self.stored())

        resumed = stored + [
            prompt("task:a", "done", origin="task", at=a + 11),
            appended("task:a", "done", origin="task", at=a + 12),
            prompt("m-2", "next", at=a + 99)]
        result = self.capture(resumed)
        self.assertEqual(result["late_notices"], ["task:a"])
        self.assertIn("task:a", self.stored(), "the row stays")
        self.assertTrue(any(event["ref"] == "notice-after-close"
                            for event in self.tconn.execute(
                                "SELECT * FROM host_events")
                            if event["message_id"] == "task:a"))

        closed = self.close(resumed)
        self.assertTrue(closed["comparison"]["match"], closed["comparison"])
        self.assertEqual(closed["comparison"]["late_notices"], ["task:a"])
        self.assertEqual(self.counts()[-1]["mismatch"], 0)

        done = self.pass_over(["m-1", "task:a", "m-2"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_late_notice_with_other_text_is_never_excused(self):
        """S2: the id **and** the hash place it; other text is a text change."""
        a = 1700000000000
        self.capture([prompt("m-1", at=a), steer("task:a", "done", at=a + 10)],
                     final=True)
        resumed = [prompt("m-1", at=a), steer("task:a", "other", at=a + 10),
                   prompt("task:a", "done", origin="task", at=a + 11)]
        info = owner_count.read_log(self.log(resumed), final=True)
        comparison = owner_count.compare(info, self.stored())
        self.assertEqual(comparison["late_notices"], [])
        self.assertEqual(comparison["text_changed"], ["task:a"])
        self.assertFalse(comparison["match"])

    def test_a_changed_copy_file_is_named(self):
        """R5: the pass hashes each row's file; changed bytes are named."""
        self.capture([prompt("m-1", at=1000)])
        self.close(at="1970-01-01T00:00:01.000000")
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=2000)])
        self.close(at="1970-01-01T00:00:02.000000")
        first = self.copies()[0]
        Path(first["path"]).write_bytes(b'{"type": "turn.prompt"}\n')
        result = self.pass_over(["m-1", "m-2"])
        self.assertFalse(result["complete"])
        self.assertIn("no longer hashes", " ".join(result["reasons"]))

    def test_a_missing_copy_file_is_named(self):
        """R5: a row whose file is gone is named, never silently skipped."""
        self.capture([prompt("m-1", at=1000)])
        self.close(at="1970-01-01T00:00:01.000000")
        self.capture([prompt("m-1", at=1000), prompt("m-2", at=2000)])
        self.close(at="1970-01-01T00:00:02.000000")
        first = self.copies()[0]
        Path(first["path"]).unlink()
        result = self.pass_over(["m-1", "m-2"])
        self.assertFalse(result["complete"])
        self.assertIn("has no file", " ".join(result["reasons"]))

    def test_the_pass_reads_the_copy_as_final(self):
        """R5: a notice-less task steer in the copy is a message, not pending."""
        a = 1700000000000
        records = [prompt("m-1", at=a), steer("task:a", "done", at=a + 10)]
        self.capture(records, final=True)
        self.close(records)
        done = self.pass_over(["m-1", "task:a"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_rewrite_is_unsettled_until_a_person_settles_it(self):
        """R7: a later pass is incomplete after a refused rewrite."""
        self.capture([prompt("m-1", at=1000)])
        self.close()
        self.log([prompt("m-9", at=2000)])
        with self.assertRaises(owner_count.CountRefused):
            self.close()
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("unsettled", " ".join(result["reasons"]))

    def test_the_pass_reports_the_newest_count(self):
        self.capture([prompt("m-1")])
        self.close(at="1970-01-01T00:00:01.000000")
        self.close(at="1970-01-01T00:00:02.000000")
        result = self.pass_over(["m-1"])
        self.assertEqual(result["counts"][SESSION]["at"],
                         "1970-01-01T00:00:02.000000")


class Invariant(_Registered):
    """THE INVARIANT: every message in every file of the custody folder is in
    the store and read."""

    A = 1700000000000

    def p(self):
        return [prompt("m-1", at=self.A)]

    def p2(self):
        return [prompt("m-1", at=self.A),
                prompt("m-2", "two", at=self.A + 5000)]

    def kill_close(self):
        """A close that dies after the copy's row, so its file has no close."""
        original = owner_count.compare

        def boom(*args, **kwargs):
            raise KeyboardInterrupt
        owner_count.compare = boom
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.close()
        finally:
            owner_count.compare = original

    def test_a_message_in_a_file_and_not_in_the_store_is_named(self):
        """1a: named with the file to capture, and that is the way out."""
        self.capture(self.p())
        self.close(self.p())
        self.close(self.p2())                # the second file holds m-2
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        reasons = " ".join(result["reasons"])
        self.assertIn("m-2 is in ", reasons)
        self.assertIn("and not in the store: capture that file", reasons)
        named = next(reason for reason in result["reasons"]
                     if "capture that file" in reason and "m-2" in reason)
        path = named.split("m-2 is in ")[1].split(" and not in the store")[0]
        owner_input.capture(self.tconn, SESSION, path, final=True)
        self.assertIn("m-2", self.stored())
        done = self.pass_over(["m-1", "m-2"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_bad_record_only_in_another_file_is_named(self):
        """1b: a bad record the closed copy does not hold is named."""
        self.capture(self.p())
        self.close(self.p())
        bad = {**prompt("m-9", at=self.A + 6000), "origin": "user"}
        self.log(self.p() + [bad])
        self.kill_close()
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("holds a record at line 2 that cannot be read",
                      " ".join(result["reasons"]))

    def test_a_message_with_no_id_in_another_file_is_named(self):
        """1b: a message without an id, outside the closed copy, is named."""
        self.capture(self.p())
        self.close(self.p())
        self.log(self.p() + [{"type": "turn.steer",
                              "origin": {"kind": "user"},
                              "input": [{"type": "text", "text": "stop"}],
                              "time": self.A + 6000}])
        self.kill_close()
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("holds a message with no id at line 2",
                      " ".join(result["reasons"]))

    def test_a_file_whose_name_is_not_its_hash_is_named(self):
        self.capture(self.p())
        self.close(self.p())
        stray = (self.custody / SESSION / ("main.jsonl." + "0" * 64))
        stray.write_bytes(self.log_path.read_bytes())
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("is not named by its hash", " ".join(result["reasons"]))

    def test_an_accounted_file_without_a_row_is_not_named(self):
        """V1: a readable file whose messages are all in the store is quiet."""
        self.capture(self.p2())
        self.close(self.p2())
        body = self.log_path.read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        named = self.custody / SESSION / ("wire.jsonl.%s" % digest)
        named.write_bytes(body)
        self.assertNotIn(named, [Path(row["path"]) for row in self.copies()])
        result = self.pass_over(["m-1", "m-2"])
        self.assertTrue(result["complete"], result["reasons"])

    def test_a_custody_folder_that_cannot_be_listed_is_named(self):
        """V1a: a folder that cannot be listed is a reason, not an empty list."""
        self.capture(self.p())
        self.close(self.p())
        real = os.scandir

        def bad(path):
            if Path(str(path)).name == SESSION:
                raise PermissionError("no listing")
            return real(path)
        owner_count.os.scandir = bad
        try:
            result = self.pass_over(["m-1"])
        finally:
            owner_count.os.scandir = real
        self.assertFalse(result["complete"])
        self.assertIn("cannot be listed", " ".join(result["reasons"]))

    def test_a_temp_file_is_read_and_removed_only_for_a_prefix(self):
        """V1b: `.tmp-` is read like any file; the next close removes a prefix.

        STO-4 stages outside custody, so a torn write no longer lands in the
        session's folder; the recovery rule is unchanged for the `.tmp-` files an
        older close (or a kill outside the staging path) left there, and the file
        is built here the way such a kill left it.
        """
        self.capture(self.p())
        self.close(self.p())
        self.log(self.p2())
        body = Path(self.log_path).read_bytes()
        folder = self.custody / SESSION
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ".tmp-0123456789abcdef").write_bytes(body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("m-2 is in", " ".join(result["reasons"]),
                      "the temp file is read like any other")
        self.close(self.p2())                 # the temp bytes are a prefix
        self.assertEqual([], [item for item in (self.custody / SESSION).iterdir()
                              if item.name.startswith(".tmp-")])

    def test_every_custody_folder_of_a_row_is_scanned(self):
        """V1c (and point 2): a folder an older row names is still scanned."""
        a = self.A
        self.capture(self.p())
        self.close(self.p())                  # the folder in force is recorded
        body = (json.dumps(prompt("m-2", "two", at=a + 5000)) + "\n").encode()
        folder = self.tmp / "older" / SESSION
        folder.mkdir(parents=True)
        path = folder / ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest())
        path.write_bytes(body)
        self.control.execute(
            "INSERT INTO host_log_copies(id, sid, path, sha256, bytes, copied_at, "
            "role_counts) VALUES(?, ?, ?, ?, ?, ?, NULL)",
            ("copy:%s:%s" % (SESSION, hashlib.sha256(body).hexdigest()), SESSION,
             str(path), hashlib.sha256(body).hexdigest(), len(body),
             "2026-01-01T00:00:00.000000"))
        self.control.commit()
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("m-2 is in", " ".join(result["reasons"]),
                      "a folder a row names is still scanned")

    def test_a_subfolder_in_the_custody_folder_is_named(self):
        """V1d: a subfolder (or a link) is named, not walked."""
        self.capture(self.p())
        self.close(self.p())
        (self.custody / SESSION / "sub").mkdir()
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("is a subfolder", " ".join(result["reasons"]))

    def test_an_unreadable_file_in_the_custody_folder_is_named(self):
        """k1: a file that cannot be read is a reason, not a skip."""
        self.capture(self.p())
        self.close(self.p())
        body = self.log_path.read_bytes() + b"\xff\xfe\n"
        stray = (self.custody / SESSION /
                 ("main.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        stray.write_bytes(body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("cannot be read", " ".join(result["reasons"]))

    def test_a_file_with_another_sessions_messages_is_named(self):
        """Point 1: a foreign file says whose it is, as text, and is named."""
        other = "00000000-1111-2222-3333-777777777777"
        session_import.import_bootstrap(
            self.control, [{"name": ">> s1/other", "host_session_id": other,
                            "bootstrap_line": 2}],
            Host({other: ">> s1/other"}))
        other_trace = self.trace.parent.parent / other / "trace.db"
        other_trace.parent.mkdir(parents=True, exist_ok=True)
        conn = schema.open_trace(other_trace, create=True)
        conn.execute(
            "INSERT INTO owner_messages(message_id, session_id, at, "
            "turn_position, text_hash, prompt_id, attribution, lane, source, "
            "unread_reason) VALUES('x-1', ?, '1970-01-01T00:00:00+00:00', NULL, "
            "?, NULL, 'unattributed', NULL, 'host_log', NULL)",
            (other, sha("other session")))
        conn.commit()
        conn.close()
        self.capture(self.p())
        self.close(self.p())
        body = (json.dumps(prompt("x-1", "other session", at=self.A)) + "\n").encode()
        path = (self.custody / SESSION /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.write_bytes(body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        reasons = " ".join(result["reasons"])
        self.assertIn("also held by session %s" % other, reasons)
        self.assertIn("capture that file", reasons)
        self.assertNotIn("capture refuses foreign messages", reasons)

    def test_a_no_id_message_at_another_line_is_named(self):
        """k5: a message without an id is known by its place and text, not text."""
        a = self.A
        stop = {"type": "turn.steer", "origin": {"kind": "user"},
                "input": [{"type": "text", "text": "stop"}], "time": a + 1}
        self.capture(self.p())
        self.close(self.p())
        self.close(self.p() + [stop])          # the closed copy holds it at 2
        other = self.p() + [prompt("m-9", at=a + 2), stop]
        body = "".join(json.dumps(record) + "\n" for record in other).encode()
        path = (self.custody / SESSION /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.write_bytes(body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("holds a message with no id at line 3",
                      " ".join(result["reasons"]))

    def test_the_first_close_still_checks_the_existing_rows(self):
        """k4: the first close compares with the rows a killed close left."""
        self.capture(self.p2())
        original = owner_count.compare

        def boom(*args, **kwargs):
            raise KeyboardInterrupt
        owner_count.compare = boom
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.close()
        finally:
            owner_count.compare = original
        self.assertIsNone(owner_count._closed_copy(self.control, SESSION))
        self.log(self.p())
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_rewritten")

    def test_an_excused_stored_id_needs_its_hash_in_a_file(self):
        """m2: an id held by a file with another text does not excuse the store's."""
        a = self.A
        self.capture(self.p())
        self.close(self.p())
        self.tconn.execute(
            "INSERT INTO owner_messages(message_id, session_id, at, "
            "turn_position, text_hash, prompt_id, attribution, lane, source, "
            "unread_reason) VALUES('m-2', ?, '1970-01-01T00:00:00+00:00', NULL, ?, "
            "NULL, 'unattributed', NULL, 'host_log', NULL)",
            (SESSION, sha("TWO")))
        self.log(self.p() + [prompt("m-2", "two", at=a + 5)])
        self.kill_close()
        self.log(self.p())
        self.close(self.p())
        result = self.pass_over(["m-1", "m-2"])
        self.assertFalse(result["complete"])
        self.assertIn("in the store and not the copy=['m-2']",
                      " ".join(result["reasons"]))

    def test_a_cut_file_is_named_and_capture_reads_it(self):
        """V2: a cut copy is read to its last full line; capture can take it."""
        a = self.A
        self.capture(self.p())
        self.close(self.p())
        body = (self.log_path.read_bytes()
                + (json.dumps(prompt("m-2", "two", at=a + 5000)) + "\n").encode()
                + b'{"ty')
        path = (self.custody / SESSION /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.write_bytes(body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("m-2 is in %s" % path, " ".join(result["reasons"]))
        owner_input.capture(self.tconn, SESSION, path, final=True)
        self.assertIn("m-2", self.stored())
        done = self.pass_over(["m-1", "m-2"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_half_last_line_is_a_note_not_a_reason(self):
        """Point 3: the pass drops the half line and says so, without refusing."""
        self.capture(self.p())
        self.close(self.p())
        body = self.log_path.read_bytes() + b'{"type": "turn.pro'
        path = (self.custody / SESSION /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.write_bytes(body)
        result = self.pass_over(["m-1"])
        self.assertTrue(result["complete"], result["reasons"])
        self.assertIn("half last line dropped in %s" % path,
                      " ".join(result["notes"]))
        self.assertFalse([reason for reason in result["reasons"]
                          if "half" in reason])

    def test_a_bom_and_one_full_line_hold_a_message(self):
        """Point 3: a BOM does not hide the one line after it."""
        self.capture(self.p())
        self.close(self.p())
        body = (b"\xef\xbb\xbf"
                + json.dumps(prompt("m-2", "two", at=self.A + 5000)).encode())
        path = (self.custody / SESSION /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.write_bytes(body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("m-2 is in %s" % path, " ".join(result["reasons"]))

    def test_a_foreign_file_is_stored_like_any_other(self):
        """Point 1 (withdrawn): capture now stores what its own log holds."""
        other = "00000000-1111-2222-3333-888888888888"
        session_import.import_bootstrap(
            self.control, [{"name": ">> s1/other", "host_session_id": other,
                            "bootstrap_line": 3}],
            Host({other: ">> s1/other"}))
        other_trace = self.trace.parent.parent / other / "trace.db"
        other_trace.parent.mkdir(parents=True, exist_ok=True)
        conn = schema.open_trace(other_trace, create=True)
        conn.execute(
            "INSERT INTO owner_messages(message_id, session_id, at, "
            "turn_position, text_hash, prompt_id, attribution, lane, source, "
            "unread_reason) VALUES('y-1', ?, '1970-01-01T00:00:00+00:00', NULL, "
            "?, NULL, 'unattributed', NULL, 'host_log', NULL)",
            (other, sha("foreign")))
        conn.commit()
        conn.close()
        body = (json.dumps(prompt("y-1", "foreign", at=self.A)) + "\n").encode()
        path = (self.custody / SESSION /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        result = owner_input.capture(self.tconn, SESSION, path, final=True)
        self.assertEqual(result["added"], ["y-1"])
        self.assertIn("y-1", self.stored())

    def test_an_id_held_by_a_file_with_another_text_is_not_in_the_store(self):
        """q2: the store is judged by the id AND the text's hash, never by the id."""
        self.capture([prompt("m-9", "nine", at=self.A)])
        self.close([prompt("m-9", "nine", at=self.A)])
        self.tconn.execute(
            "INSERT INTO owner_messages(message_id, session_id, at, "
            "turn_position, text_hash, prompt_id, attribution, lane, source, "
            "unread_reason) VALUES('m-1', ?, '1970-01-01T00:00:00+00:00', NULL, ?, "
            "NULL, 'unattributed', NULL, 'host_log', NULL)",
            (SESSION, sha("hello")))
        self.tconn.commit()
        body = (json.dumps(prompt("m-1", "HELLO", at=self.A)) + "\n").encode()
        path = (self.custody / SESSION /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.write_bytes(body)
        result = self.pass_over(["m-9", "m-1"])
        self.assertIn("m-1 is in %s and not in the store: capture that file" % path,
                      " ".join(result["reasons"]))

    def test_the_same_id_with_two_texts_in_two_files_is_a_decision(self):
        """Small: two texts for one id across the files; a person must decide."""
        hello = [prompt("m-1", "hello", at=self.A)]
        other = [prompt("m-1", "HELLO", at=self.A)]
        self.capture(hello)
        self.close(hello)
        self.log(other)
        with self.assertRaises(owner_count.CountRefused):
            self.close()
        owner_count.settle_rewrite(self.control, SESSION, "sam", "ok")
        self.close(other)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("carries more than one text across the custody files: a "
                      "person must decide", " ".join(result["reasons"]))


class Others(_Registered):
    """Point 1: other stores are read only when an id asks, once per pass."""

    A = 1700000000000
    OTHER = "00000000-1111-2222-3333-666666666666"
    SECOND = "00000000-1111-2222-3333-999999999999"

    def p(self):
        return [prompt("m-1", at=self.A)]

    def another(self, session, lane):
        session_import.import_bootstrap(
            self.control, [{"name": lane, "host_session_id": session,
                            "bootstrap_line": 2}], Host({session: lane}))
        trace = self.trace.parent.parent / session / "trace.db"
        trace.parent.mkdir(parents=True, exist_ok=True)
        return trace

    def holder(self, records, session=None, lane=">> s1/holder"):
        """An imported session that captured a log and closed it in its folder."""
        session = session or self.OTHER
        trace = self.another(session, lane)
        conn = schema.open_trace(trace, create=True)
        self.addCleanup(conn.close)
        cust = self.tmp / ("custody-" + session)
        log = write_log(self.tmp / "elsewhere" / (session + ".jsonl"), records)
        owner_input.capture(conn, session, log, final=True)
        owner_count.close_session(self.control, conn, session, log, cust,
                                  screen=clean)
        ids = [record.get("promptId") for record in records]
        return {"session": session, "trace": trace, "custody": cust,
                "ids": [one for one in ids if one]}

    def foreign_file(self, body, custody=None, session=SESSION):
        path = ((custody or self.custody) / session /
                ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest()))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    def counting_open(self):
        calls = []
        original = owner_count._open_readonly

        def counted(path):
            calls.append(str(path))
            return original(path)
        owner_count._open_readonly = counted
        self.addCleanup(setattr, owner_count, "_open_readonly", original)
        return calls

    def test_no_other_store_is_opened_when_there_is_nothing_to_name(self):
        holder = self.holder([prompt("x-1", at=self.A)])
        self.capture(self.p())
        self.close(self.p())
        calls = self.counting_open()
        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace},
             {"session": self.OTHER, "trace": holder["trace"]}],
            [{"session": SESSION, "ids": ["m-1"]},
             {"session": self.OTHER, "ids": holder["ids"]}])
        self.assertTrue(result["complete"], result["reasons"])
        self.assertEqual(calls, [], "nothing was unnamed, so nothing was read")

    def test_a_store_that_cannot_be_read_is_named_in_the_hint(self):
        trace = self.another(self.OTHER, ">> s1/holder")
        trace.write_bytes(b"this is not a store" * 64)
        self.capture(self.p())
        self.close(self.p())
        body = (json.dumps(prompt("x-1", "anyone", at=self.A)) + "\n").encode()
        self.foreign_file(body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        reasons = " ".join(result["reasons"])
        self.assertIn("capture that file", reasons)
        self.assertIn("could not be read: %s" % self.OTHER, reasons)
        self.assertIn(self.OTHER, reasons)

    def test_the_other_stores_are_opened_once_per_pass_not_per_session(self):
        holder = self.holder([prompt("x-1", at=self.A)])
        second = self.holder([prompt("n-1", at=self.A)], session=self.SECOND,
                             lane=">> s1/second")
        self.capture(self.p())
        self.close(self.p())
        body = (json.dumps(prompt("x-1", "other session", at=self.A))
                + "\n").encode()
        self.foreign_file(body)
        self.foreign_file(body, custody=second["custody"],
                          session=self.SECOND)
        calls = self.counting_open()
        result = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace},
             {"session": self.SECOND, "trace": second["trace"]},
             {"session": self.OTHER, "trace": holder["trace"]}],
            [{"session": SESSION, "ids": ["m-1"]},
             {"session": self.SECOND, "ids": second["ids"]},
             {"session": self.OTHER, "ids": holder["ids"]}])
        self.assertFalse(result["complete"])
        reasons = " ".join(result["reasons"])
        self.assertIn("also held by session %s" % self.OTHER, reasons)
        self.assertEqual(len(calls), len(set(calls)),
                         "no store is opened twice in one pass")
        self.assertEqual(len(calls), 3, "one open per imported store")


class Folder(_Registered):
    """Point 2: one custody folder per session, recorded before its first file."""

    A = 1700000000000

    def p(self):
        return [prompt("m-1", at=self.A)]

    def p2(self):
        return [prompt("m-1", at=self.A),
                prompt("m-2", "two", at=self.A + 5000)]

    def test_the_folder_is_recorded_before_the_first_file(self):
        self.assertIsNone(owner_count._last_control_event(
            self.control, SESSION, "custody_folder"),
            "nothing is recorded before a close")
        self.close(self.p())
        recorded = owner_count._last_control_event(
            self.control, SESSION, "custody_folder")
        self.assertEqual(recorded["payload"]["folder"],
                         str(self.custody / SESSION))

    def test_a_close_into_another_folder_is_refused_by_name(self):
        self.capture(self.p())
        self.close(self.p())
        self.log(self.p2())
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.close_session(self.control, self.tconn, SESSION,
                                      self.log_path, self.tmp / "custody2",
                                      screen=clean)
        self.assertEqual(caught.exception.code, "custody_folder_changed")
        self.assertIn(str(self.custody / SESSION), str(caught.exception.detail))
        other = self.tmp / "custody2" / SESSION
        self.assertEqual([], [entry.name for entry in os.scandir(
            sweeper.extended_path(other))] if other.exists() else [],
            "no file is written into the other folder")
        self.assertEqual(owner_count._recorded_custody_folder(
            self.control, SESSION), str(self.custody / SESSION),
            "the note did not move")

    def test_the_recorded_folder_is_scanned_before_any_row(self):
        """A close killed after its file, before its row: the folder is scanned."""
        self.capture(self.p())
        self.log(self.p2())
        # STO-4: the file reaches custody after the scan; the kill that leaves a
        # file with no row is now between the placement and the row
        original = owner_count._remove_temp_prefixes

        def boom(*args, **kwargs):
            raise KeyboardInterrupt
        owner_count._remove_temp_prefixes = boom
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.close()
        finally:
            owner_count._remove_temp_prefixes = original
        self.assertEqual(self.copies(), [], "the kill left no row")
        self.assertIsNone(owner_count._closed_copy(self.control, SESSION))
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("m-2 is in", " ".join(result["reasons"]))

    def test_an_older_row_sets_the_folder_when_there_is_no_record(self):
        """Sessions from before the record: their first row's folder counts."""
        body = (json.dumps(prompt("m-1", at=self.A)) + "\n").encode()
        older = self.tmp / "older" / SESSION
        older.mkdir(parents=True)
        path = older / ("wire.jsonl.%s" % hashlib.sha256(body).hexdigest())
        path.write_bytes(body)
        self.control.execute(
            "INSERT INTO host_log_copies(id, sid, path, sha256, bytes, copied_at, "
            "role_counts) VALUES(?, ?, ?, ?, ?, ?, NULL)",
            ("copy:%s:%s" % (SESSION, hashlib.sha256(body).hexdigest()), SESSION,
             str(path), hashlib.sha256(body).hexdigest(), len(body),
             "2026-01-01T00:00:00.000000"))
        self.control.commit()
        self.log(self.p())
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "custody_folder_changed")
        self.assertIn(str(older), str(caught.exception.detail))

    # -- X1: the folder is proved and resolved before the note -------------
    def note(self):
        return owner_count._last_control_event(self.control, SESSION,
                                               "custody_folder")

    def deep_close(self, root):
        return owner_count.close_session(self.control, self.tconn, SESSION,
                                         self.log_path, root, screen=clean)

    def files_in(self, folder):
        try:
            return [entry.name for entry in os.scandir(
                sweeper.extended_path(folder))]
        except OSError:
            return []

    def test_a_first_close_into_a_folder_that_cannot_be_made_leaves_no_note(self):
        (self.tmp / "afile").write_text("x", encoding="utf-8")
        self.capture(self.p())
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.deep_close(self.tmp / "afile" / "custody")
        # STO-4: the first thing a close makes is its staging folder *inside*
        # the root, so a root that cannot hold it is refused there, by name --
        # before the folder's note and before anything of the log is staged
        self.assertEqual(caught.exception.code, "staging_unusable")
        self.assertIn(".staging", str(caught.exception), caught.exception)
        self.assertIsNone(self.note(), "a refusal before the proof leaves no note")
        if not Path("Q:/").exists():
            with self.assertRaises(owner_count.CountRefused) as caught:
                self.deep_close(Path("Q:/nodrive/custody"))
            self.assertEqual(caught.exception.code, "staging_unusable")
            self.assertIsNone(self.note())
        self.deep_close(self.custody)
        self.assertEqual(self.note()["payload"]["folder"],
                         owner_count._real_path(self.custody / SESSION))

    def test_a_close_through_a_junction_is_the_real_folder(self):
        real = self.tmp / "realc"
        real.mkdir()
        junction = self.tmp / "jc"
        if not _make_junction(junction, real):
            self.skipTest("this filesystem cannot make a junction")
        self.addCleanup(lambda: os.rmdir(junction) if junction.exists() else None)
        self.capture(self.p())
        self.deep_close(junction)
        self.assertEqual(self.note()["payload"]["folder"],
                         owner_count._real_path(real / SESSION))
        self.assertEqual(self.note()["payload"]["folder"],
                         str(real / SESSION), "the note holds the plain real path")
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])
        self.deep_close(real)
        self.assertEqual(len(self.copies()), 1)
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_every_spelling_of_the_folder_is_the_same_folder(self):
        self.capture(self.p())
        self.deep_close(self.custody)
        row_path = self.copies()[0]["path"]
        base = self.custody
        forms = [str(base) + os.sep, str(base).upper(),
                 str(base).replace("\\", "/"), str(base / ".." / base.name),
                 "\\\\?\\" + str(base)]
        buffer = ctypes.create_unicode_buffer(600)
        ctypes.windll.kernel32.GetShortPathNameW(str(base), buffer, 600)
        if buffer.value and buffer.value.lower() != str(base).lower():
            forms.append(buffer.value)
        for form in forms:
            with self.subTest(form=form):
                self.deep_close(form)
        self.assertEqual(len(self.copies()), 1, "one copy, one row")
        self.assertEqual(self.copies()[0]["path"], row_path)
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_relative_folder_is_made_absolute(self):
        first, second = self.tmp / "d1", self.tmp / "d2"
        first.mkdir()
        second.mkdir()
        self.capture(self.p())
        here = os.getcwd()
        try:
            os.chdir(first)
            self.deep_close(Path("cust"))
        finally:
            os.chdir(here)
        recorded = owner_count._real_path(first / "cust" / SESSION)
        self.assertEqual(self.note()["payload"]["folder"], recorded)
        try:
            os.chdir(second)
            with self.assertRaises(owner_count.CountRefused) as caught:
                self.deep_close(Path("cust"))
        finally:
            os.chdir(here)
        self.assertEqual(caught.exception.code, "custody_folder_changed")
        self.assertIn(recorded, str(caught.exception.detail))

    def test_a_note_with_no_file_and_no_row_is_replaced(self):
        self.capture(self.p())
        # STO-4 moved the write: the bytes are staged outside custody, and the
        # placement is what leaves the note without its file
        original = owner_count._place
        owner_count._place = lambda *args: (_ for _ in ()).throw(
            KeyboardInterrupt())
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.deep_close(self.tmp / "first")
        finally:
            owner_count._place = original
        self.assertEqual(self.note()["payload"]["folder"],
                         owner_count._real_path(self.tmp / "first" / SESSION))
        self.assertEqual(self.copies(), [])
        self.assertEqual(self.files_in(self.tmp / "first" / SESSION), [])
        self.deep_close(self.custody)
        self.assertEqual(self.note()["payload"]["folder"],
                         owner_count._real_path(self.custody / SESSION))
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_note_with_a_file_is_not_replaced(self):
        self.capture(self.p())
        # a kill after the placement and before the row: the file is in custody
        original = owner_count._remove_temp_prefixes
        owner_count._remove_temp_prefixes = lambda *args: (
            _ for _ in ()).throw(KeyboardInterrupt())
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.deep_close(self.tmp / "first")
        finally:
            owner_count._remove_temp_prefixes = original
        self.assertTrue(self.files_in(self.tmp / "first" / SESSION),
                        "the kill left its file")
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.deep_close(self.custody)
        self.assertEqual(caught.exception.code, "custody_folder_changed")

    def test_a_note_in_another_spelling_is_the_same_folder(self):
        """An older note spelled another way names the same folder."""
        self.capture(self.p())
        self.deep_close(self.custody)
        self.control.execute("BEGIN IMMEDIATE")
        owner_count._record_custody_folder(
            self.control, SESSION, str(self.custody / SESSION).upper(),
            "2026-01-01T00:00:00.000000")
        self.control.execute("COMMIT")
        self.deep_close(self.custody)
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_lost_folder_is_restored_at_the_recorded_path(self):
        self.capture(self.p())
        self.deep_close(self.custody)
        shutil.rmtree(self.custody)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("the copy", " ".join(result["reasons"]))
        self.deep_close(self.custody)
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])

    # -- follow-up: network folders, every note, a folder unreadable now ---
    def test_a_network_path_keeps_its_unc_form(self):
        """The text alone: `\\?\\UNC\\srv\\share` is `\\srv\\share` again."""
        self.assertEqual(owner_count._plain_prefix("\\\\?\\UNC\\srv\\share\\x"),
                         "\\\\srv\\share\\x")
        self.assertEqual(owner_count._plain_prefix("\\\\?\\C:\\x"), "C:\\x")
        self.assertEqual(owner_count._plain_prefix("\\\\srv\\share\\x"),
                         "\\\\srv\\share\\x")
        self.assertEqual(owner_count._real_path(self.tmp),
                         owner_count._plain_prefix(os.path.realpath(
                             sweeper.extended_path(self.tmp))))

    def test_a_custody_folder_on_the_local_admin_share_keeps_its_unc_form(self):
        share = Path("\\\\localhost\\C$")
        if not share.is_dir():
            self.skipTest("\\\\localhost\\C$ is not reachable")
        unc = share / str(self.tmp)[3:]
        if not unc.is_dir():
            self.skipTest("the admin share does not hold this folder")
        self.capture(self.p())
        self.deep_close(unc / "custody")
        recorded = self.note()["payload"]["folder"]
        self.assertEqual(recorded,
                         str(owner_count._real_path(unc / "custody" / SESSION)))
        self.assertTrue(recorded.startswith("\\\\"),
                        "a share keeps its UNC form: %s" % recorded)
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_folder_of_an_older_note_is_scanned_too(self):
        """A note the next close replaced: the first folder's file is still read."""
        self.capture(self.p())
        older = self.tmp / "older"
        self.control.execute("BEGIN IMMEDIATE")
        owner_count._record_custody_folder(
            self.control, SESSION, str(owner_count._real_path(older / SESSION)),
            "2026-01-01T00:00:00.000000")
        self.control.execute("COMMIT")
        self.deep_close(self.custody)          # the empty note is replaced
        self.assertEqual(self.note()["payload"]["folder"],
                         owner_count._real_path(self.custody / SESSION))
        body = (json.dumps(prompt("m-2", "two", at=self.A + 5000))
                + "\n").encode()
        path = write_custody_stray(older, body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("m-2 is in %s" % path, " ".join(result["reasons"]))

    def test_a_recorded_folder_that_does_not_exist_is_no_reason(self):
        self.capture(self.p())
        self.deep_close(self.custody)
        self.control.execute("BEGIN IMMEDIATE")
        owner_count._record_custody_folder(
            self.control, SESSION,
            str(owner_count._real_path(self.tmp / "gone" / SESSION)),
            "2026-01-01T00:00:00.000000")
        self.control.execute("COMMIT")
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])
        self.deep_close(self.custody)
        self.assertEqual(self.note()["payload"]["folder"],
                         owner_count._real_path(self.custody / SESSION),
                         "a folder really gone is replaced by the next close")

    # -- a drive or a share away for a moment is not "gone" ----------------
    def free_drive(self):
        for letter in "QRSTUVWXYZ":
            if not os.path.exists(letter + ":\\"):
                return letter + ":"
        self.skipTest("every drive letter Q..Z is in use on this machine")

    def record_note(self, folder):
        self.control.execute("BEGIN IMMEDIATE")
        owner_count._record_custody_folder(
            self.control, SESSION, folder, "2026-01-01T00:00:00.000000")
        self.control.execute("COMMIT")

    def test_a_drive_that_is_not_there_is_named_not_skipped(self):
        missing = self.free_drive() + "\\nodrive\\custody\\" + SESSION
        self.capture(self.p())
        self.deep_close(self.custody)
        self.record_note(missing)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("cannot be listed", " ".join(result["reasons"]))
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.deep_close(self.tmp / "another")
        self.assertEqual(caught.exception.code, "custody_folder_changed")
        self.assertIn(missing, str(caught.exception.detail))

    def test_a_share_that_is_not_there_is_named_not_skipped(self):
        if os.path.isdir("\\\\localhost\\nosuchshare"):
            self.skipTest("\\\\localhost\\nosuchshare exists on this machine")
        missing = "\\\\localhost\\nosuchshare\\custody\\" + SESSION
        self.capture(self.p())
        self.deep_close(self.custody)
        self.record_note(missing)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("cannot be listed", " ".join(result["reasons"]))
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.deep_close(self.tmp / "another")
        self.assertEqual(caught.exception.code, "custody_folder_changed")

    def test_a_folder_whose_stat_is_refused_is_named_not_skipped(self):
        self.capture(self.p())
        self.deep_close(self.custody)
        real = os.stat

        def bad(path, *args, **kwargs):
            if Path(str(path)).name == SESSION:
                raise PermissionError("no stat")
            return real(path, *args, **kwargs)
        owner_count.os.stat = bad
        try:
            result = self.pass_over(["m-1"])
            with self.assertRaises(owner_count.CountRefused) as caught:
                self.deep_close(self.tmp / "another")
        finally:
            owner_count.os.stat = real
        self.assertFalse(result["complete"])
        self.assertIn("cannot be listed", " ".join(result["reasons"]))
        self.assertEqual(caught.exception.code, "custody_folder_changed")

    def test_a_note_whose_folder_cannot_be_read_is_not_replaced(self):
        self.capture(self.p())
        original = owner_count._place
        owner_count._place = lambda *args: (_ for _ in ()).throw(
            KeyboardInterrupt())
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.deep_close(self.tmp / "first")
        finally:
            owner_count._place = original
        self.assertIsNotNone(self.note())
        self.assertEqual(self.copies(), [], "no file and no row")
        real = os.scandir

        def bad(path):
            if Path(str(path)).name == SESSION:
                raise PermissionError("no listing")
            return real(path)
        owner_count.os.scandir = bad
        try:
            with self.assertRaises(owner_count.CountRefused) as caught:
                self.deep_close(self.custody)
        finally:
            owner_count.os.scandir = real
        self.assertEqual(caught.exception.code, "custody_folder_changed")


class Deep(_Registered):
    """The long form (point 6): a custody folder, or a file in it, past MAX_PATH."""

    A = 1700000000000

    def p(self):
        return [prompt("m-1", at=self.A)]

    def deep_root(self, want_file=True):
        """A custody root deep enough that the session folder, or its file, passes 260."""
        root = self.tmp
        number = 0
        while True:
            folder = root / SESSION
            if want_file:
                if len(str(folder)) + 80 > 262 and len(str(folder)) < 260:
                    return root
            elif len(str(folder)) > 262:
                return root
            number += 1
            root = root / (("%02d" % number) + "d" * 43)

    def check_lengths(self, root, want_file=True):
        folder = root / SESSION
        if want_file:
            self.assertGreater(len(str(folder)) + 80, 260)
            self.assertLess(len(str(folder)), 260)
        else:
            self.assertGreater(len(str(folder)), 260)

    def close_into(self, root):
        return owner_count.close_session(self.control, self.tconn, SESSION,
                                         self.log_path, root, screen=clean)

    def stray(self, root, body):
        return write_custody_stray(root, body)

    def test_a_file_name_past_260_is_complete(self):
        root = self.deep_root()
        self.check_lengths(root)
        self.capture(self.p())
        self.close_into(root)
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_message_in_a_file_past_260_is_named_and_captured(self):
        root = self.deep_root()
        self.capture(self.p())
        self.close_into(root)
        body = (json.dumps(prompt("m-2", "two", at=self.A + 5000))
                + "\n").encode()
        path = write_custody_stray(root, body)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("m-2 is in %s and not in the store: capture that file"
                      % path, " ".join(result["reasons"]))
        owner_input.capture(self.tconn, SESSION, path, final=True)
        self.assertIn("m-2", self.stored())
        done = self.pass_over(["m-1", "m-2"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_file_past_260_that_cannot_be_read_is_named(self):
        root = self.deep_root()
        self.capture(self.p())
        self.close_into(root)
        write_custody_stray(root, b"\xff\xfe not utf-8\n")
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("cannot be read", " ".join(result["reasons"]))

    def test_a_folder_past_260_is_complete(self):
        root = self.deep_root(want_file=False)
        self.check_lengths(root, want_file=False)
        self.capture(self.p())
        self.close_into(root)
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])


class Closed(_Registered):
    """T1/T2: THE CLOSED COPY is the last close's, by event seq, never by
    copied_at; the pass, the prefix rule, the settlement and the history use it.
    """

    A = 1700000000000

    def p(self):
        return [prompt("m-1", at=self.A)]

    def p2(self):
        return [prompt("m-1", at=self.A),
                prompt("m-2", "two", at=self.A + 5000)]

    def digest(self, records=None):
        if records is not None:
            self.log(records)
        return hashlib.sha256(self.log_path.read_bytes()).hexdigest()

    def plant(self, raw, name="main.jsonl"):
        destination = (self.custody / SESSION /
                       ("%s.%s" % (name, hashlib.sha256(raw).hexdigest())))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        return destination

    def test_the_pass_uses_the_copy_the_last_close_closed(self):
        """T1a: the closed copy decides, not the row with the latest copied_at."""
        self.capture(self.p2() + [prompt("m-3", "three", at=self.A + 9000)])
        self.close(self.p2(), at="1970-01-01T00:00:05.000000")
        grown = self.p2() + [prompt("m-3", "three", at=self.A + 9000)]
        closed = self.close(grown, at="1970-01-01T00:00:01.000000")
        here = self.digest()
        self.assertEqual(closed["copy"]["sha256"], here)
        self.assertEqual(owner_count._newest_copy(self.control, SESSION)["sha256"],
                         here, "the closed copy, not the row with the later stamp")
        result = self.pass_over(["m-1", "m-2", "m-3"])
        self.assertTrue(result["complete"], result["reasons"])

    def test_an_old_cut_file_is_never_the_pass_copy(self):
        """T1c: a planted older copy with a newer mtime decides nothing."""
        self.capture(self.p2())
        self.close(self.p2())
        here = self.digest(self.p2())
        self.tconn.execute("DELETE FROM owner_messages WHERE message_id='m-2'")
        time.sleep(0.05)
        self.digest(self.p())                 # the log becomes the cut (P)...
        self.plant(self.log_path.read_bytes(), "cut")   # ...with a newer mtime
        self.log(self.p2())
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        self.assertIn("in the copy and not the store=['m-2']",
                      " ".join(result["reasons"]))
        self.assertEqual(owner_count._newest_copy(self.control, SESSION)["sha256"],
                         here)

    def test_the_closed_copy_is_the_last_close_by_seq_not_time(self):
        """T1b: two closes with inverted stamps; the later seq stands."""
        self.capture(self.p())
        self.close(self.p(), at="2099-01-01T00:00:00.000000")
        self.capture(self.p2())
        closed = self.close(self.p2(), at="1970-01-01T00:00:01.000000")
        self.assertEqual(owner_count._newest_copy(self.control, SESSION)["sha256"],
                         closed["copy"]["sha256"])
        self.assertTrue(self.pass_over(["m-1", "m-2"])["complete"])


class Settle(_Registered):
    """S3: settle_rewrite is the only thing that clears a log_rewritten."""

    def rewrite(self):
        a = 1700000000000
        self.capture([{"type": "metadata", "time": 1}, prompt("m-1", at=a)])
        self.close([{"type": "metadata", "time": 1}, prompt("m-1", at=a)])
        self.log([{"type": "metadata", "time": 2}, prompt("m-1", at=a)])
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_rewritten")
        return a

    def lost_rewrite(self):
        """Close a log with m-1 and m-2, then rewrite it without m-2."""
        a = 1700000000000
        kept = [prompt("m-1", at=a)]
        full = kept + [prompt("m-2", "two", at=a + 5000)]
        self.capture(full)
        self.close(full)
        self.log(kept)
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_rewritten")
        return kept, full

    def test_settling_names_the_ids_only_the_old_copy_holds(self):
        """T3: the ids lost by the rewrite stay information in the event, and a
        stored one is excused by the file that holds it — and still needs its
        coverage or an unread reason."""
        kept, _ = self.lost_rewrite()
        settled = owner_count.settle_rewrite(self.control, SESSION, "sam", "reset")
        self.assertEqual(settled["lost"],
                         [{"id": "m-2", "sha256": sha("two")}])
        event = self.control.execute("SELECT payload FROM events WHERE id=?",
                                     (settled["event_id"],)).fetchone()
        self.assertEqual(json.loads(event["payload"])["lost"], settled["lost"])
        before = self.pass_over(["m-1"])
        self.assertFalse(before["complete"])
        self.assertIn("close the settled log", " ".join(before["reasons"]))
        self.close(kept)                     # close the settled log
        uncovered = self.pass_over(["m-1"])
        self.assertFalse(uncovered["complete"],
                         "an excused id still needs its coverage")
        self.assertIn("no lane input covers it", " ".join(uncovered["reasons"]))
        done = self.pass_over(["m-1", "m-2"])
        self.assertTrue(done["complete"], done["reasons"])
        self.assertTrue(any("m-2 is not in the closed copy" in note
                            for note in done["notes"]), done["notes"])

    def test_an_excused_stored_id_with_an_unread_reason_is_complete(self):
        """k3: an unread reason counts for an excused id, not only coverage."""
        kept, _ = self.lost_rewrite()
        owner_count.settle_rewrite(self.control, SESSION, "sam", "reset")
        self.close(kept)
        done = owner_count.evidence_pass(
            self.control,
            [{"session": SESSION, "trace": self.trace,
              "unread": [{"id": "m-2", "reason": "gone"}]}],
            [{"session": SESSION, "lane": LANE, "ids": ["m-1"]}])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_message_in_a_custody_file_comes_back_by_capturing_it(self):
        """1a: not in the store -> named with the file, and that is the way out."""
        kept, _ = self.lost_rewrite()
        settled = owner_count.settle_rewrite(self.control, SESSION, "sam", "reset")
        self.tconn.execute("DELETE FROM owner_messages WHERE message_id='m-2'")
        self.close(kept)
        result = self.pass_over(["m-1"])
        self.assertFalse(result["complete"])
        reasons = " ".join(result["reasons"])
        self.assertIn("m-2 is in ", reasons)
        self.assertIn("and not in the store: capture that file", reasons)
        self.assertIn(settled["old_path"], reasons)
        owner_input.capture(self.tconn, SESSION, settled["old_path"], final=True)
        self.assertIn("m-2", self.stored())
        done = self.pass_over(["m-1", "m-2"])
        self.assertTrue(done["complete"], done["reasons"])

    def test_a_future_at_settles_nothing_later(self):
        """T3: order is seq; a stamped time decides nothing."""
        a = 1700000000000
        kept = [prompt("m-1", at=a)]
        self.capture(kept)
        self.close(kept, at="1970-01-01T00:00:01.000000")
        self.log([prompt("m-1", "hello", at=a + 7)])
        with self.assertRaises(owner_count.CountRefused):
            self.close(at="2099-01-01T00:00:00.000000")
        settled = owner_count.settle_rewrite(self.control, SESSION, "sam", "ok",
                                             at="1970-01-01T00:00:01.000000")
        self.assertTrue(settled["event_id"])
        self.assertFalse(any("unsettled" in reason
                             for reason in self.pass_over(["m-1"])["reasons"]))
        self.log([prompt("m-1", "hello again", at=a + 8)])
        with self.assertRaises(owner_count.CountRefused):
            self.close()
        self.assertIn("unsettled",
                      " ".join(self.pass_over(["m-1"])["reasons"]))

    def test_settling_b_c_b_works(self):
        """T3: the event id carries the revision, so B, C, B is three events."""
        a = 1700000000000
        first = [prompt("m-1", at=a)]
        second = [prompt("m-1", "hello", at=a + 7)]
        third = [prompt("m-1", "hello", at=a + 8)]
        self.capture(first)
        self.close(first)
        ids = []
        for content in (second, third, second):
            self.log(content)
            with self.assertRaises(owner_count.CountRefused):
                self.close()
            ids.append(owner_count.settle_rewrite(
                self.control, SESSION, "sam", "ok")["event_id"])
            self.close(content)
        self.assertEqual(len(set(ids)), 3, ids)

    def test_a_complete_last_line_without_a_newline_is_no_half_line(self):
        """T2/n5: the half-line rule is only for a last line that is not JSON."""
        a = 1700000000000
        first = [prompt("m-1", at=a), prompt("m-2", at=a + 1)]
        body = "".join(json.dumps(record) + "\n" for record in first[:-1])
        self.log_path.write_bytes((body + json.dumps(first[-1])).encode("utf-8"))
        self.close()
        self.log([first[0], prompt("m-9", at=a + 1)])
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_rewritten")

    def test_the_prefix_rule_compares_a_half_last_line_up_to_its_last_full_line(self):
        """T2/n5: a half last line is cut at its last full line; a complete last
        line without a newline is no half line."""
        full = (json.dumps(prompt("m-1", at=1000)) + "\n").encode("utf-8")
        half = full + b'{"type": "tur'
        raw = full + (json.dumps({"type": "metadata", "time": 1001})
                      + "\n").encode("utf-8")
        path = self.tmp / "old.jsonl"
        path.write_bytes(half)
        base = {"path": str(path), "bytes": len(half),
                "sha256": hashlib.sha256(half).hexdigest()}
        self.assertTrue(owner_count._prefix_matches(raw, base))
        complete = full + json.dumps(prompt("m-2", at=1002)).encode("utf-8")
        path.write_bytes(complete)
        base = {"path": str(path), "bytes": len(complete),
                "sha256": hashlib.sha256(complete).hexdigest()}
        self.assertFalse(owner_count._prefix_matches(raw, base))

    def test_settle_rewrite_is_the_only_thing_that_clears_a_rewrite(self):
        self.rewrite()
        before = self.pass_over(["m-1"])
        self.assertFalse(before["complete"])
        self.assertIn("unsettled", " ".join(before["reasons"]))

        settled = owner_count.settle_rewrite(self.control, SESSION, "sam",
                                             "the agent restarted the log")
        self.assertNotEqual(settled["old_sha256"], settled["new_sha256"])
        event = self.control.execute(
            "SELECT * FROM events WHERE id=?", (settled["event_id"],)).fetchone()
        self.assertEqual(event["actor"], "sam")
        payload = json.loads(event["payload"])
        self.assertEqual(payload["old_sha256"], settled["old_sha256"])
        self.assertEqual(payload["new_sha256"], settled["new_sha256"])
        self.assertIn("restarted", payload["reason"])

        after = self.pass_over(["m-1"])
        self.assertFalse(after["complete"],
                         "a settlement is not a close: close the settled log")
        self.assertIn("close the settled log", " ".join(after["reasons"]))
        self.close([{"type": "metadata", "time": 2},
                    prompt("m-1", at=1700000000000)])
        done = self.pass_over(["m-1"])
        self.assertTrue(done["complete"], done["reasons"])
        self.assertTrue(any("settled by sam" in note for note in done["notes"]))

        # putting the old log back is a new, unsettled rewrite: it clears nothing
        self.log([{"type": "metadata", "time": 1},
                  prompt("m-1", at=1700000000000)])
        with self.assertRaises(owner_count.CountRefused):
            self.close()
        again = self.pass_over(["m-1"])
        self.assertFalse(again["complete"])
        self.assertIn("unsettled", " ".join(again["reasons"]))

    def test_a_settled_log_is_the_base_of_the_prefix_rule(self):
        a = self.rewrite()
        owner_count.settle_rewrite(self.control, SESSION, "sam", "mine")
        grown = [{"type": "metadata", "time": 2}, prompt("m-1", at=a),
                 prompt("m-2", "two", at=a + 5000)]
        self.capture(grown)
        closed = self.close(grown)
        self.assertTrue(closed["comparison"]["match"], closed["comparison"])
        self.assertGreaterEqual(len(list((self.custody / SESSION).iterdir())), 3,
                                "the old, the settled and the new file stay")
        done = self.pass_over(["m-1", "m-2"])
        self.assertTrue(done["complete"], done["reasons"])
        self.assertTrue(any("settled by sam" in note for note in done["notes"]))

    def test_a_half_last_line_is_compared_up_to_its_last_full_line(self):
        a = 1700000000000
        self.capture([prompt("m-1", at=a)])
        self.log_path.write_bytes(self.log_path.read_bytes() + b'{"type": "tur')
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_truncated")
        records = [prompt("m-1", at=a), {"type": "metadata", "time": a + 1}]
        closed = self.close(records)
        self.assertTrue(closed["comparison"]["match"], closed["comparison"])
        self.assertEqual(len(self.copies()), 2)

    def test_after_a_close_of_the_settled_log_that_log_is_the_base(self):
        """m3: once the settled log is closed, its bytes are the base."""
        a = 1700000000000
        first = [prompt("m-1", at=a)]
        second = [prompt("m-1", "hello", at=a + 7)]
        self.capture(first)
        self.close(first)
        self.log(second)
        with self.assertRaises(owner_count.CountRefused):
            self.close()
        owner_count.settle_rewrite(self.control, SESSION, "sam", "ok")
        grown = second + [prompt("m-2", "two", at=a + 5000)]
        self.capture(grown)
        self.close(grown)
        self.log([second[0], prompt("m-2", "TWO", at=a + 5000)])
        with self.assertRaises(owner_count.CountRefused) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "log_rewritten")

    def test_the_count_row_and_the_close_event_are_one_unit(self):
        """m5: a close that cannot record its copy leaves no count row behind."""
        self.capture([prompt("m-1", at=1000)])
        original = owner_count._control_event

        def boom(conn, session, control, *args, **kwargs):
            if control == "closed_copy":
                raise RuntimeError("injected")
            return original(conn, session, control, *args, **kwargs)
        owner_count._control_event = boom
        try:
            with self.assertRaises(RuntimeError):
                self.close()
        finally:
            owner_count._control_event = original
        self.assertEqual(self.counts(), [], "the count row rolled back")
        self.assertIsNone(owner_count._closed_copy(self.control, SESSION))

    def test_settle_lists_an_id_whose_text_changed(self):
        """m1: the lost list compares hashes, not only the ids' presence."""
        hello = [prompt("m-1", "hello", at=1700000000000)]
        other = [prompt("m-1", "HELLO", at=1700000000000)]
        self.capture(hello)
        self.close(hello)
        self.log(other)
        with self.assertRaises(owner_count.CountRefused):
            self.close()
        settled = owner_count.settle_rewrite(self.control, SESSION, "sam", "ok")
        self.assertEqual(settled["lost"],
                         [{"id": "m-1", "sha256": sha("hello")}])

    def test_settle_rewrite_refuses_when_nothing_is_unsettled(self):
        self.capture([prompt("m-1", at=1000)])
        self.close()
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.settle_rewrite(self.control, SESSION, "sam", "why")
        self.assertEqual(caught.exception.code, ifc.REQUEST_NOT_BOUND)
        with self.assertRaises(owner_count.CountRefused) as missing:
            owner_count.settle_rewrite(self.control, SESSION, " ", "why")
        self.assertEqual(missing.exception.code, ifc.ARGUMENT_MISSING)
        with self.assertRaises(owner_count.CountRefused) as absent:
            owner_count.settle_rewrite(self.control, "not-imported", "sam", "why")
        self.assertEqual(absent.exception.code, ifc.REQUEST_NOT_BOUND)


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
                                        self.log_path, self.custody,
                                        screen=clean)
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
            at="1970-01-01T00:00:00+00:00")["prompt_id"])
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


class Ids(_Registered):
    """STO-4 r18: a session id is one path component, refused by name otherwise.

    The id is a folder under the custody root, the staging file's name and the
    marker's file name; `..` walks out of the root (where the agent writes),
    `.staging` writes a "copy" into the folder no reader scans, `CON` is not a
    folder here. One rule (`session_component`), every caller.
    """

    BAD = ("..", ".", ".staging", ".hidden", "x.", "a/b", "a\\b", "a b",
           "CON", "con.txt", "COM1", "lpt9", "nul", "x" * 129, "a:b", "a*")

    def test_the_rule_refuses_each_shape_by_name(self):
        for sid in self.BAD:
            with self.subTest(sid=sid):
                with self.assertRaises(owner_count.CountRefused) as caught:
                    owner_count.session_component(sid)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID,
                                 (sid, caught.exception))
                self.assertIn("one path component", str(caught.exception))

    def test_a_plain_component_is_accepted(self):
        for sid in ("sess-1", "a_b.c", "00000000-1111-2222-3333-444444444444",
                    "S1.lane-2"):
            self.assertEqual(owner_count.session_component(sid), sid)

    def test_no_path_is_written_for_a_refused_id(self):
        self.log([prompt("m-1")])
        escape = self.tmp / "escape"
        for sid in ("../escape", ".staging"):
            with self.subTest(sid=sid):
                with self.assertRaises(owner_count.CountRefused) as caught:
                    owner_count.copy_to_custody(self.control, sid, self.log_path,
                                                self.custody, screen=clean)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
                with self.assertRaises(owner_count.CountRefused) as caught:
                    owner_count.close_session(self.control, self.tconn, sid,
                                              self.log_path, self.custody,
                                              screen=clean)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertFalse(escape.exists(), "a copy was written outside custody")
        self.assertEqual(self.copies(), [])


class CaseTwin(_Registered):
    """STO-4 r19: two ids that differ only in case are two sessions, two folders.

    `second-s4e.md` finding 1: `ABC` and `abc` are one folder and one marker file
    on a case-insensitive volume, so one session's copy lands in the other's
    folder and the second marker overwrites the first. The **name** of a session's
    path is the lower-case id for a lower-case id, and the lower-case id plus a
    short digest of the original for any id with a capital: two names, two paths.
    """

    def register(self, *sids):
        for sid in sids:
            self.control.execute(
                "INSERT INTO sessions(sid, name, state, lane) VALUES(?, ?, "
                "'active', ?)", (sid, ">> s1/lane", "s1/lane"))
        self.control.commit()

    def close_both(self):
        self.log([prompt("m-1")])
        self.register("ABC", "abc")
        return [owner_count.close_session(self.control, self.tconn, sid,
                                          self.log_path, self.custody,
                                          screen=clean)
                for sid in ("ABC", "abc")]

    def test_the_names_of_a_case_twin_differ(self):
        lower = owner_count.path_name("abc")
        upper = owner_count.path_name("ABC")
        self.assertEqual(lower, "abc")
        self.assertNotEqual(lower, upper, "one name for two sessions")
        self.assertTrue(upper.startswith("abc-"), upper)
        self.assertEqual(upper, upper.lower(), upper)
        self.assertEqual(owner_count.path_name("ABC"), upper,
                         "the name is not stable")
        self.assertEqual(owner_count.path_name("Abc") == upper, False,
                         "two capital spellings share one name")
        for one in (lower, upper, owner_count.path_name("Abc")):
            self.assertEqual(owner_count.session_component(one), one)

    def test_the_twin_closed_first_does_not_take_the_other_s_place(self):
        """The lead's hole: with `abc` closed first, `ABC` must not land in its
        folder — on a case-insensitive volume `(root/"ABC").is_dir()` is true
        because `abc` exists, and the old folder counts only by its exact name."""
        self.log([prompt("m-1")])
        self.register("ABC", "abc")
        lower = owner_count.close_session(self.control, self.tconn, "abc",
                                          self.log_path, self.custody,
                                          screen=clean)
        upper = owner_count.close_session(self.control, self.tconn, "ABC",
                                          self.log_path, self.custody,
                                          screen=clean)
        self.assertNotEqual(
            os.path.normcase(str(Path(lower["copy"]["path"]).parent)),
            os.path.normcase(str(Path(upper["copy"]["path"]).parent)),
            "the capital id landed in the lower-case twin's folder")
        self.assertIn(owner_count.path_name("abc"), lower["copy"]["path"])
        self.assertIn(owner_count.path_name("ABC"), upper["copy"]["path"])

    def test_the_evidence_index_does_not_read_a_twin_s_store(self):
        """The third old-name lookup: `exact_child`, which the pass's index uses
        (r20). The index's own query filters by sid, so the naming rule is what
        is shown here: `abc` on disk is not `ABC`."""
        self.custody.mkdir(parents=True, exist_ok=True)
        twin = self.custody / "abc"
        twin.mkdir()
        self.assertIsNone(owner_count.exact_child(self.custody, "ABC"),
                          "a twin's folder answered the capital id's name")
        self.assertEqual(owner_count.exact_child(self.custody, "abc"), twin)
        own = self.custody / "XYZ"
        own.mkdir()
        self.assertEqual(owner_count.exact_child(self.custody, "XYZ"), own)

    def test_an_old_folder_counts_only_by_its_exact_name(self):
        """`_session_folder`'s literal case: `abc` on disk is not `ABC`'s old one."""
        self.custody.mkdir(parents=True, exist_ok=True)
        (self.custody / "abc").mkdir()
        self.assertEqual(
            os.path.normcase(str(owner_count._session_folder(self.custody,
                                                             "ABC"))),
            os.path.normcase(str(self.custody / owner_count.path_name("ABC"))),
            "a twin's folder was taken for the capital id's old one")
        (self.custody / "LEG").mkdir()
        self.assertEqual(owner_count._session_folder(self.custody, "LEG"),
                         self.custody / "LEG",
                         "an exact old folder was not found")

    def test_two_case_twins_close_into_two_folders_and_two_rows(self):
        closed = self.close_both()
        paths = [Path(one["copy"]["path"]) for one in closed]
        self.assertNotEqual(os.path.normcase(str(paths[0].parent)),
                            os.path.normcase(str(paths[1].parent)),
                            "one custody folder holds both sessions")
        self.assertEqual(self.copies()[0]["path"] == self.copies()[1]["path"],
                         False, "one row names both")
        for one, sid in zip(closed, ("ABC", "abc")):
            self.assertIn(owner_count.path_name(sid), one["copy"]["path"])

    def test_an_existing_capital_id_folder_is_found(self):
        """A close made before the rule: its literal folder is used, not lost."""
        self.log([prompt("m-1")])
        self.register("LEG")
        legacy = Path(self.custody) / "LEG"
        legacy.mkdir(parents=True)
        closed = owner_count.close_session(self.control, self.tconn, "LEG",
                                           self.log_path, self.custody,
                                           screen=clean)
        self.assertEqual(Path(closed["copy"]["path"]).parent, legacy)

    def test_an_existing_capital_id_folder_with_a_note_is_named(self):
        """A note that names another folder is refused by name, never doubled."""
        self.log([prompt("m-1")])
        self.register("PIN")
        one = Path(self.custody) / "PIN"
        one.mkdir(parents=True)
        (one / "an-earlier-copy.jsonl").write_bytes(b"a close's own bytes")
        other = Path(self.custody) / "PIN-other"
        other.mkdir(parents=True)
        timestamp = "1970-01-01T00:00:00.000000"
        self.control.execute("BEGIN IMMEDIATE")
        owner_count._record_custody_folder(self.control, "PIN", str(one),
                                           timestamp)
        self.control.execute("COMMIT")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.close_session(self.control, self.tconn, "PIN",
                                      self.log_path, other, screen=clean)
        self.assertEqual(caught.exception.code, "custody_folder_changed")
        self.assertIn(str(one), str(caught.exception))


class Codes(_Registered):
    """The four codes of a close the pending file owed a node (r21).

    Each is reached on the shipped path — `copy_to_custody` / `close_session`
    over a real store and a real log — and the node names the exact code; before
    this the only place these codes were named was `docs/controls/pending.json`.
    """

    def test_scan_required_is_the_code_of_a_close_with_no_screener(self):
        self.log([prompt("m-1")])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "scan_required")
        self.assertEqual(sorted((Path(self.custody) / owner_count.STAGING_DIR)
                                .glob("*.log"))
                         if (Path(self.custody) / owner_count.STAGING_DIR)
                         .is_dir() else [], [], "a staged file was left")

    def test_staging_unusable_is_the_code_of_a_root_that_cannot_hold_it(self):
        self.log([prompt("m-1")])
        self.custody.mkdir(parents=True, exist_ok=True)
        (self.custody / owner_count.STAGING_DIR).write_bytes(
            b"a file where the staging folder must be")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody, screen=clean)
        self.assertEqual(caught.exception.code, "staging_unusable")
        self.assertIn(owner_count.STAGING_DIR, str(caught.exception))

    def test_staging_unreadable_is_the_code_of_a_staged_file_that_changed(self):
        self.log([prompt("m-1")])

        def screen(path):
            # the staged file goes before the place: the bytes hashed again are
            # not there, and nothing unscreened may be placed
            os.unlink(path)
            return {"state": "clean"}

        closed = owner_count.close_session(self.control, self.tconn, SESSION,
                                           self.log_path, self.custody,
                                           screen=screen)
        self.assertEqual(closed["copy"]["state"], "withheld", closed["copy"])
        self.assertEqual(closed["copy"]["why"], "staging_unreadable",
                         closed["copy"])
        self.assertEqual(self.copies(), [])

    def test_staging_held_is_the_code_of_a_file_another_close_holds(self):
        self.log([prompt("m-1")])
        path = owner_count._staging_path(self.custody, SESSION)
        holder = owner_count._hold(path)              # the other close's lock
        self.addCleanup(owner_count._release, holder,
                        owner_count._lock_path(path))
        original = owner_count._staging_path
        owner_count._staging_path = lambda custody, session: path
        try:
            with self.assertRaises(owner_count.CountRefused) as caught:
                owner_count.copy_to_custody(self.control, SESSION,
                                            self.log_path, self.custody,
                                            screen=clean)
        finally:
            owner_count._staging_path = original
        self.assertEqual(caught.exception.code, "staging_held")


class Staging(_Registered):
    """STO-4 r17: one staging name per close, this project's own folder only,
    the bytes placed are the bytes screened, and a dead close's file is swept.

    `judge/second-s3x.md` findings 1, 2, 3, 5, 6 and 7 — each mechanism is held
    here at the seam the finding named, and the lane-less close (finding 4) is
    the tick's own node in `test_gov_incident_scan`.
    """

    def files_in_staging(self, root=None):
        folder = Path(root or self.custody) / owner_count.STAGING_DIR
        return sorted(one.name for one in folder.glob("*.log")) if \
            folder.is_dir() else []

    def test_one_staging_name_per_close_never_two(self):
        first = owner_count._staging_path(self.custody, SESSION)
        second = owner_count._staging_path(self.custody, SESSION)
        self.assertNotEqual(first, second, "two closes shared one staging name")
        for one in (first, second):
            self.assertTrue(one.name.startswith(SESSION + "."), one.name)
        self.assertEqual(os.path.normcase(str(first.parent)),
                         os.path.normcase(str(self.custody / owner_count.STAGING_DIR)))

    def test_a_second_close_of_the_session_cannot_change_what_the_first_places(self):
        """Finding 1's run, at the seam: two stagings, two names, one placement."""
        self.log([prompt("m-1")])
        real = owner_count.copy_to_custody
        seen = {}

        def screen(path):
            if not seen:
                seen["first"] = str(path)
                # a second close of the same session stages other bytes and
                # withholds them; the first must still place exactly its own
                real(self.control, SESSION, self.log_path, self.custody,
                     screen=lambda _p: {"state": "incident",
                                        "incident": "INC-other"})
            return {"state": "clean"}

        placed = real(self.control, SESSION, self.log_path, self.custody,
                      screen=screen)
        body = Path(placed["path"]).read_bytes()
        self.assertEqual(hashlib.sha256(body).hexdigest(), placed["sha256"])
        self.assertNotEqual(seen["first"], placed["path"], "one staging path")
        self.assertEqual(self.files_in_staging(), [], "a staging file stayed")

    def test_the_sweep_is_this_projects_folder_and_never_its_parent(self):
        """Findings 2 and 3: the old geometry (a sibling `.staging`) is untouched."""
        other = self.tmp / "other-project"
        other.mkdir()
        theirs = other / owner_count.STAGING_DIR
        theirs.mkdir()
        running = theirs / (SESSION + ".1-dead.log")
        running.write_bytes(b"another project's running close")
        old = time.time() - 2 * owner_count.STAGING_AGE_S
        os.utime(running, (old, old))
        sibling = self.tmp / "custody.staging"
        sibling.mkdir()
        dead_sibling = sibling / ("%s.log" % SESSION)
        dead_sibling.write_bytes(b"the old geometry's file")
        os.utime(dead_sibling, (old, old))

        self.log([prompt("m-1")])
        self.close()
        self.assertEqual(owner_count.sweep_staging(self.custody), [])
        self.assertTrue(running.is_file(), "another project's file was swept")
        self.assertTrue(dead_sibling.is_file(), "the parent was globbed")

    def test_the_sweep_takes_a_dead_closes_file_and_leaves_a_live_one(self):
        """Finding 6: what a killed close left is removed; a running one is not."""
        folder = owner_count.staging_folder(self.custody)
        dead = folder / ("%s.1-aaaa.log" % SESSION)
        dead.write_bytes(b"a killed close's bytes")
        old = time.time() - 2 * owner_count.STAGING_AGE_S
        os.utime(dead, (old, old))
        fresh = folder / ("%s.2-bbbb.log" % SESSION)
        fresh.write_bytes(b"a close writing now")
        held = folder / ("%s.3-cccc.log" % SESSION)
        held.write_bytes(b"this process's own close")
        os.utime(held, (old, old))
        owner_count._IN_FLIGHT.add(os.path.abspath(str(held)))
        try:
            removed = owner_count.sweep_staging(self.custody)
        finally:
            owner_count._IN_FLIGHT.discard(os.path.abspath(str(held)))
        self.assertEqual([Path(one).name for one in removed], [dead.name])
        self.assertTrue(fresh.is_file(), "a live close's file was swept")
        self.assertTrue(held.is_file(), "an in-flight file was swept")

    def test_a_failed_place_removes_the_staged_copy_and_the_next_close_places(self):
        """Finding 5: the bytes go with the failure; the close can be retried."""
        self.log([prompt("m-1")])
        original = owner_count._place

        def refused(staging, destination):
            raise owner_count.CountRefused(
                "custody_unwritable", "copy_to_custody", str(destination))
        owner_count._place = refused
        try:
            with self.assertRaises(owner_count.CountRefused) as caught:
                owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                            self.custody, screen=clean)
        finally:
            owner_count._place = original
        self.assertEqual(caught.exception.code, "custody_unwritable")
        self.assertEqual(self.files_in_staging(), [], "the staged bytes stayed")
        placed = owner_count.copy_to_custody(self.control, SESSION,
                                             self.log_path, self.custody,
                                             screen=clean)
        self.assertTrue(Path(placed["path"]).is_file())

    def test_a_close_with_no_screener_is_refused_by_name(self):
        """Finding 7: nothing is placed in custody unscanned, ever."""
        self.log([prompt("m-1")])
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody)
        self.assertEqual(caught.exception.code, "scan_required")
        self.assertEqual(self.files_in_staging(), [])
        self.assertEqual(self.copies(), [])

    def test_a_live_closes_file_is_held_by_its_lock_not_by_its_age(self):
        """Finding 1: a close in another process is found by its lock (r18)."""
        staging = owner_count._staging_path(self.custody, SESSION)
        staging.write_bytes(b"another process's close, still running")
        stale = time.time() - 10 * owner_count.STAGING_AGE_S
        os.utime(staging, (stale, stale))
        holder = owner_count._hold(staging)        # what the other close holds
        try:
            self.assertEqual(owner_count.sweep_staging(self.custody), [],
                             "a live close's file was swept by its age")
            self.assertTrue(staging.is_file())
        finally:
            owner_count._release(holder, owner_count._lock_path(staging))
        self.assertEqual([Path(one).name for one in
                          owner_count.sweep_staging(self.custody)],
                         [staging.name], "a dead close's file was not swept")

    def test_a_close_leaves_no_lock_file_behind(self):
        self.log([prompt("m-1")])
        placed = owner_count.copy_to_custody(self.control, SESSION,
                                             self.log_path, self.custody,
                                             screen=clean)
        self.assertTrue(Path(placed["path"]).is_file())
        folder = self.custody / owner_count.STAGING_DIR
        self.assertEqual(sorted(one.name for one in folder.glob("*")), [],
                         "a staging or lock file stayed")

    def test_a_folder_that_cannot_be_made_leaves_no_staged_copy(self):
        """Finding 2: the key goes with every refusal, not only a place's."""
        self.log([prompt("m-1")])
        self.custody.mkdir(parents=True, exist_ok=True)
        (self.custody / SESSION).write_bytes(b"a file where the folder must be")
        with self.assertRaises(owner_count.CountRefused) as caught:
            owner_count.copy_to_custody(self.control, SESSION, self.log_path,
                                        self.custody, screen=clean)
        self.assertIn(caught.exception.code,
                      ("custody_unwritable", "staging_unusable"))
        self.assertEqual(self.files_in_staging(), [], "the staged copy stayed")

    def test_a_withheld_close_is_no_closed_copy_and_no_custody_folder(self):
        """Finding 4's readers: the host's own folder is never taken for custody."""
        self.log([prompt("m-1")])
        closed = owner_count.close_session(
            self.control, self.tconn, SESSION, self.log_path, self.custody,
            screen=lambda _p: {"state": "incident", "incident": "INC-held"})
        self.assertEqual(closed["copy"]["state"], "withheld", closed["copy"])
        self.assertEqual(closed["copy"]["path"], str(self.log_path))
        self.assertIsNone(owner_count._closed_copy(self.control, SESSION))
        self.assertIsNone(owner_count._newest_copy(self.control, SESSION))
        self.assertEqual(owner_count._custody_folders(
            owner_count._closed_copy(self.control, SESSION), []), [])
        self.assertEqual(self.copies(), [])
        self.assertEqual([one for one in (
            self.custody / SESSION).iterdir()] if (self.custody / SESSION).is_dir()
            else [], [])


if __name__ == "__main__":
    unittest.main()
