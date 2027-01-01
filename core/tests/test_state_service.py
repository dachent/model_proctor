#!/usr/bin/env python3
"""The state-service transport: spool envelope, snapshot, init lock (4.3a #1).

The defaults this pins, and why each is a control and not a preference:

  * one JSON file per request under `spool/<sid>/`, written under a temporary
    name and renamed — a governor that dies mid-write leaves a temp file, never
    a half request; the answer is a file beside it;
  * readers see a snapshot with its tick time, and it reads STALE after two
    ticks: a fresh-looking board built on an old snapshot is the failure this
    prevents, so a missing or corrupt snapshot is stale with its reason;
  * `init` writes only under an exclusive lock and only while no governor is
    running (a fresh snapshot means one is).

Every directory here is temporary; nothing is written under a real state root.

Run: python -m unittest discover -s core/tests -v
"""
import time
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import state_service as svc  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-spool-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.spool = self.tmp / "spool"
        self.state = self.tmp / "state"
        self.spool.mkdir()
        self.state.mkdir()

    def request(self, **overrides):
        values = {"request_id": "REQ-1", "sid": "sid-1", "verb": "status",
                  "register_revision": 3}
        values.update(overrides)
        return ifc.StateRequest(**values)


class _Locked(_Base):
    """A real file held open with no sharing, the way a replace sees it."""

    def hold(self, path, seconds):
        """Open `path` for read with share mode 0 and close it after `seconds`."""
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
        handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80,
                                      None)
        self.assertNotIn(handle, (None, ctypes.c_void_p(-1).value))
        timer = threading.Timer(seconds, kernel32.CloseHandle, (handle,))
        timer.start()
        self.addCleanup(timer.join, 5)
        return handle


class SharingRetryTest(_Locked):
    """B: a file a replace is putting in place is "not there yet", not a failure.

    The tests hold the real file open with no sharing, so the error is the one
    Windows produces — no sleep, no patch of the filesystem.
    """

    def answer(self, **overrides):
        return ifc.StateAnswer("REQ-1", True, answered_at="2026-12-22T00:00:00",
                               **overrides)

    def test_a_reader_waits_for_a_file_being_replaced(self):
        svc.write_request(self.spool, self.request())
        svc.write_answer(self.spool, self.answer())
        path = svc.answer_path(self.spool, "sid-1", "REQ-1")
        started = time.monotonic()
        self.hold(path, 0.2)
        body = svc.read_answer(self.spool, "sid-1", "REQ-1")
        self.assertTrue(body.ok)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_an_await_that_outlasts_the_lock_refuses_with_the_error(self):
        svc.write_request(self.spool, self.request())
        svc.write_answer(self.spool, self.answer())
        path = svc.answer_path(self.spool, "sid-1", "REQ-1")
        started = time.monotonic()
        self.hold(path, 3.0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.await_answer(self.spool, "sid-1", "REQ-1", timeout=0.3,
                             poll=0.01)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)
        self.assertIn("PermissionError", caught.exception.detail or "")

    def test_a_writer_waits_for_a_file_being_replaced_and_leaves_no_temp(self):
        svc.write_snapshot(self.state, {"a": 1}, 1)
        path = svc.snapshot_path(self.state)
        self.hold(path, 0.2)
        svc.write_snapshot(self.state, {"a": 2}, 2)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["payload"],
                         {"a": 2})
        self.assertEqual(list(path.parent.glob(svc.TEMP_PREFIX + "*")), [])

    def test_a_writer_that_outlasts_the_lock_refuses_and_leaves_no_temp(self):
        svc.write_snapshot(self.state, {"a": 1}, 1)
        path = svc.snapshot_path(self.state)
        started = time.monotonic()
        self.hold(path, 3.0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.write_snapshot(self.state, {"a": 2}, 2)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)
        self.assertEqual(list(path.parent.glob(svc.TEMP_PREFIX + "*")), [])

    def test_an_await_waits_past_the_short_read_retry(self):
        """The lead's case: a 1.0 s hold outlasts read_answer's 0.5 s window.

        `await_answer` has its own rule — a busy refusal means "not there yet"
        until *its* timeout — and this is the case that shows it: the read's own
        retry has already expired when the file becomes free.
        """
        svc.write_request(self.spool, self.request())
        svc.write_answer(self.spool, self.answer())
        path = svc.answer_path(self.spool, "sid-1", "REQ-1")
        started = time.monotonic()
        self.hold(path, 1.0)
        body = svc.await_answer(self.spool, "sid-1", "REQ-1", timeout=5,
                                poll=0.05)
        self.assertTrue(body.ok)
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertGreaterEqual(time.monotonic() - started, 0.9)

    def test_each_writer_names_its_own_call_when_it_refuses(self):
        """A refused write says which write refused, not `write_request`.

        The three callers are driven with `os.replace` failing as it does over a
        held file (a lock cannot be put on a file that does not exist yet), so
        each refusal carries its own call name, and no temporary file stays.
        """
        from unittest import mock
        svc.write_request(self.spool, self.request())
        cases = (
            ("write_request",
             lambda: svc.write_request(self.spool,
                                       self.request(request_id="REQ-2"))),
            ("write_answer", lambda: svc.write_answer(self.spool,
                                                      self.answer())),
            ("write_snapshot",
             lambda: svc.write_snapshot(self.state, {"a": 1}, 1)),
        )
        for call, run in cases:
            with self.subTest(call=call):
                with mock.patch.object(svc, "READ_RETRY_SECONDS", 0),                         mock.patch.object(
                            svc.os, "replace",
                            side_effect=PermissionError(13, "busy")):
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        run()
                self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)
                self.assertEqual(caught.exception.call, call)
                self.assertTrue(caught.exception.interface == "StateService")
                self.assertEqual(list(self.spool.parent.rglob(
                    svc.TEMP_PREFIX + "*")), [])

    def test_a_corrupt_answer_is_refused_at_once(self):
        svc.write_request(self.spool, self.request())
        path = svc.answer_path(self.spool, "sid-1", "REQ-1")
        path.write_text("{", encoding="utf-8")
        started = time.monotonic()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.read_answer(self.spool, "sid-1", "REQ-1")
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)


class EnvelopeTest(_Base):
    def test_a_request_lands_under_its_session_as_one_json_file(self):
        path = svc.write_request(self.spool, self.request())
        self.assertEqual(path.name, "req-REQ-1.json")
        self.assertEqual(path.parent, self.spool / "sid-1")
        self.assertTrue(path.is_file())
        self.assertEqual([p.name for p in path.parent.glob("*.tmp-*")], [])

    def test_the_request_round_trips(self):
        written = self.request(payload={"a": 1}, ticket_key="PROJ-1",
                               resume_hash="abc")
        path = svc.write_request(self.spool, written)
        read = svc.read_request(path)
        self.assertEqual(read.request_id, "REQ-1")
        self.assertEqual(read.verb, "status")
        self.assertEqual(read.register_revision, 3)
        self.assertEqual(read.payload, {"a": 1})
        self.assertEqual(read.ticket_key, "PROJ-1")
        self.assertEqual(read.resume_hash, "abc")

    def test_the_file_is_written_under_a_temporary_name_and_renamed(self):
        written = []
        original = os.replace

        def spy(src, dst):
            written.append((Path(src), Path(dst)))
            return original(src, dst)

        with mock.patch.object(svc.os, "replace", side_effect=spy):
            path = svc.write_request(self.spool, self.request())
        self.assertEqual(len(written), 1)
        source, target = written[0]
        self.assertIn(".tmp-", source.name)
        self.assertEqual(target, path)
        self.assertEqual(source.parent, target.parent)

    def test_a_session_id_that_is_a_path_is_refused(self):
        for sid in ("../evil", "a/b", "a\\b", "a:b", ""):
            with self.subTest(sid=sid):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    svc.write_request(self.spool, self.request(sid=sid))
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_a_request_id_that_is_a_path_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused):
            svc.write_request(self.spool, self.request(request_id="../x"))

    def test_a_request_without_a_verb_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.write_request(self.spool, self.request(verb=""))
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_a_request_carrying_a_negative_revision_is_a_stale_request(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.write_request(self.spool, self.request(register_revision=-1))
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)

    def test_the_answer_is_a_file_beside_the_request(self):
        svc.write_request(self.spool, self.request())
        answer = ifc.StateAnswer("REQ-1", True, payload={"state": "ACTIVE"},
                                 answered_at="2026-12-21T00:00:00",
                                 register_revision=3)
        path = svc.write_answer(self.spool, answer)
        self.assertEqual(path.name, "ans-REQ-1.json")
        self.assertEqual(path.parent, self.spool / "sid-1")
        read = svc.read_answer(self.spool, "sid-1", "REQ-1")
        self.assertEqual(read.request_id, "REQ-1")
        self.assertTrue(read.ok)
        self.assertEqual(read.payload, {"state": "ACTIVE"})

    def test_an_unanswered_request_is_pending_not_empty(self):
        with self.assertRaises(svc.AnswerPending):
            svc.read_answer(self.spool, "sid-1", "REQ-1")

    def test_waiting_past_the_timeout_is_pending_with_the_request_named(self):
        with self.assertRaises(svc.AnswerPending) as caught:
            svc.await_answer(self.spool, "sid-1", "REQ-1", timeout=0.05,
                             poll=0.01)
        self.assertEqual(caught.exception.request_id, "REQ-1")

    def test_an_answer_written_just_after_the_wait_arrives(self):
        import threading

        svc.write_request(self.spool, self.request())

        def later():
            svc.write_answer(self.spool, ifc.StateAnswer("REQ-1", True,
                                                         answered_at="t"))
        timer = threading.Timer(0.05, later)
        timer.start()
        self.addCleanup(timer.cancel)
        answer = svc.await_answer(self.spool, "sid-1", "REQ-1", timeout=5,
                                  poll=0.01)
        self.assertTrue(answer.ok)

    def test_a_corrupt_request_file_refuses(self):
        path = self.spool / "sid-1" / "req-REQ-1.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.read_request(path)
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)

    def test_a_corrupt_answer_file_refuses(self):
        path = self.spool / "sid-1" / "ans-REQ-1.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"ok": True}), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.read_answer(self.spool, "sid-1", "REQ-1")
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)


class IdentifierTest(_Base):
    """B3: one strict shape, checked on write and on read."""

    def test_a_trailing_newline_is_refused(self):
        for sid in ("a" + chr(10), "a" + chr(13)):
            with self.subTest(sid=repr(sid)):
                with self.assertRaises(ifc.InterfaceRefused):
                    svc.write_request(self.spool, self.request(sid=sid))

    def test_a_trailing_dot_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused):
            svc.write_request(self.spool, self.request(sid="a."))

    def test_dot_and_dotdot_are_refused(self):
        for sid in (".", "..", "...", "-lead"):
            with self.subTest(sid=sid):
                with self.assertRaises(ifc.InterfaceRefused):
                    svc.write_request(self.spool, self.request(sid=sid))

    def test_device_names_are_refused(self):
        for sid in ("CON", "nul", "COM1", "LPT9", "aux.txt"):
            with self.subTest(sid=sid):
                with self.assertRaises(ifc.InterfaceRefused):
                    svc.write_request(self.spool, self.request(sid=sid))

    def test_reserved_characters_are_refused(self):
        for sid in ("a?", "a*", "a b", "a\tb", "a:b"):
            with self.subTest(sid=sid):
                with self.assertRaises(ifc.InterfaceRefused):
                    svc.write_request(self.spool, self.request(sid=sid))

    def test_a_case_only_collision_is_refused(self):
        svc.write_request(self.spool, self.request(sid="Lane"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.write_request(self.spool, self.request(sid="lane"))
        self.assertEqual(caught.exception.code, ifc.CASE_COLLISION)

    def test_a_reused_request_id_refuses_instead_of_overwriting(self):
        svc.write_request(self.spool, self.request(verb="first"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.write_request(self.spool, self.request(verb="second"))
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        self.assertEqual(svc.read_request(
            svc.request_path(self.spool, "sid-1", "REQ-1")).verb, "first")

    def test_a_body_must_be_the_request_its_path_names(self):
        directory = self.spool / "sid-1"
        directory.mkdir(parents=True)
        for name, body in (
                ("req-REQ-1.json", {"request_id": "other", "sid": "sid-1",
                                    "verb": "v", "register_revision": 1}),
                ("req-REQ-2.json", {"request_id": "REQ-2", "sid": "sid-9",
                                    "verb": "v", "register_revision": 1})):
            with self.subTest(name=name):
                (directory / name).write_text(json.dumps(body), encoding="utf-8")
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    svc.read_request(directory / name)
                self.assertEqual(caught.exception.code, ifc.REQUEST_NOT_BOUND)

    def test_a_revision_that_is_not_a_number_is_refused(self):
        directory = self.spool / "sid-1"
        directory.mkdir(parents=True)
        path = directory / "req-REQ-3.json"
        path.write_text(json.dumps({"request_id": "REQ-3", "sid": "sid-1",
                                    "verb": "v", "register_revision": "abc"}),
                        encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused):
            svc.read_request(path)

    def test_an_answer_goes_only_to_the_session_that_asked(self):
        svc.write_request(self.spool, self.request(request_id="same", sid="a"))
        svc.write_request(self.spool, self.request(request_id="same", sid="b"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.write_answer(self.spool, ifc.StateAnswer("same", True,
                                                         answered_at="t"))
        self.assertEqual(caught.exception.code, ifc.ANSWER_NOT_BOUND)
        path = svc.write_answer(self.spool, ifc.StateAnswer(
            "same", True, answered_at="t", payload={"sid": "b"}))
        self.assertEqual(path.parent.name, "b")
        with self.assertRaises(svc.AnswerPending):
            svc.read_answer(self.spool, "a", "same")

    def test_ok_is_a_json_boolean(self):
        directory = self.spool / "sid-1"
        directory.mkdir(parents=True)
        (directory / "ans-REQ-4.json").write_text(
            json.dumps({"request_id": "REQ-4", "ok": "false"}), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.read_answer(self.spool, "sid-1", "REQ-4")
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)

    def test_a_refused_answer_carries_its_code(self):
        svc.write_request(self.spool, self.request())
        with self.assertRaises(ifc.InterfaceRefused):
            svc.write_answer(self.spool, ifc.StateAnswer("REQ-1", False,
                                                         answered_at="t"))


class ReadRefusalTest(_Base):
    """B7: a non-UTF-8 file and a second answer are typed refusals."""

    def test_a_non_utf8_request_is_a_typed_refusal(self):
        directory = self.spool / "sid-1"
        directory.mkdir(parents=True)
        path = directory / "req-u.json"
        path.write_bytes(b"\xff\xfe{")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.read_request(path)
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)

    def test_a_non_utf8_lock_is_a_typed_refusal(self):
        self.state.mkdir(parents=True, exist_ok=True)
        svc.lock_path(self.state).write_bytes(b"\xff\xfe")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)

    def test_a_non_utf8_snapshot_is_stale(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "snapshot.json").write_bytes(b"\xff\xfe")
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:00")
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_unreadable")

    def test_a_second_answer_is_refused(self):
        svc.write_request(self.spool, self.request())
        svc.write_answer(self.spool, ifc.StateAnswer("REQ-1", True,
                                                     answered_at="t"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            svc.write_answer(self.spool, ifc.StateAnswer("REQ-1", True,
                                                         answered_at="t2"))
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        self.assertEqual(svc.read_answer(self.spool, "sid-1", "REQ-1").answered_at,
                         "t")


class SnapshotTest(_Base):
    def write(self, at="2026-12-21T00:00:00", tick=7, payload=None):
        return svc.write_snapshot(self.state, payload or {"tickets": 2},
                                  tick=tick, at=at)

    def test_a_snapshot_carries_its_tick_and_its_time(self):
        self.write()
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:01")
        self.assertFalse(snap.stale)
        self.assertEqual(snap.tick, 7)
        self.assertEqual(snap.tick_at, "2026-12-21T00:00:00")
        self.assertEqual(snap.payload, {"tickets": 2})

    def test_it_reads_stale_at_two_ticks(self):
        self.write()
        two = "2026-12-21T00:01:00"      # exactly 2 x 30 s later
        snap = svc.read_snapshot(self.state, now=two, tick_seconds=30)
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_stale")

    def test_just_inside_two_ticks_is_fresh(self):
        self.write()
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:59",
                                 tick_seconds=30)
        self.assertFalse(snap.stale)

    def test_a_missing_snapshot_is_stale_and_says_why(self):
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:00")
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_missing")
        self.assertEqual(snap.payload, {})

    def test_a_corrupt_snapshot_is_stale_and_says_why(self):
        (self.state / "snapshot.json").write_text("{", encoding="utf-8")
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:00")
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_unreadable")

    def test_a_snapshot_of_the_wrong_shape_is_stale(self):
        (self.state / "snapshot.json").write_text(json.dumps({"tick": 1}),
                                                  encoding="utf-8")
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:00")
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_unreadable")

    def test_the_snapshot_is_written_atomically(self):
        written = []
        original = os.replace

        def spy(src, dst):
            written.append(Path(src).name)
            return original(src, dst)

        with mock.patch.object(svc.os, "replace", side_effect=spy):
            self.write()
        self.assertEqual(len(written), 1)
        self.assertIn(".tmp-", written[0])

    def test_a_future_dated_snapshot_is_stale(self):
        """B2: a clock that ran ahead is not a fresh board."""
        self.write(at="2099-01-01T00:00:00")
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:00")
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_future")

    def test_a_snapshot_without_a_payload_is_stale(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "snapshot.json").write_text(
            json.dumps({"tick": 1, "tick_at": "2026-12-21T00:00:00",
                        "payload": None}), encoding="utf-8")
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:00")
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_no_payload")

    def test_a_zero_byte_snapshot_is_stale(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "snapshot.json").write_bytes(b"")
        snap = svc.read_snapshot(self.state, now="2026-12-21T00:00:00")
        self.assertTrue(snap.stale)
        self.assertEqual(snap.reason, "snapshot_unreadable")

    def test_a_writer_may_not_write_a_payload_less_snapshot(self):
        with self.assertRaises(ifc.InterfaceRefused):
            svc.write_snapshot(self.state, None, 1)

    def test_two_snapshots_do_not_leave_a_temp_file(self):
        self.write(tick=1)
        self.write(tick=2)
        self.assertEqual([p.name for p in self.state.glob("*.tmp-*")], [])


class InitLockTest(_Base):
    def test_init_takes_the_lock_in_a_fresh_state_root(self):
        with svc.init_lock(self.state, "lead") as lock:
            self.assertEqual(lock.holder, "lead")
            self.assertTrue((self.state / "init.lock").is_file())

    def test_the_lock_is_gone_after_the_block(self):
        with svc.init_lock(self.state, "lead"):
            pass
        self.assertFalse((self.state / "init.lock").exists())
        with svc.init_lock(self.state, "lead"):
            pass

    def test_a_second_init_is_refused_while_the_lock_is_held(self):
        with svc.init_lock(self.state, "lead"):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                with svc.init_lock(self.state, "other"):
                    pass
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)

    def test_init_is_refused_while_a_governor_is_running(self):
        svc.write_snapshot(self.state, {}, tick=1, at="2026-12-21T00:00:00")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead", now="2026-12-21T00:00:05"):
                pass
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("governor", caught.exception.detail)

    def test_init_refuses_a_future_snapshot(self):
        """B7: a clock that ran ahead means whether a governor runs is unknown."""
        svc.write_snapshot(self.state, {}, tick=1, at="2099-01-01T00:00:00")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead", now="2026-12-21T00:00:00"):
                pass
        self.assertEqual(caught.exception.code, ifc.SNAPSHOT_UNREADABLE)
        self.assertIn("by hand", caught.exception.detail)

    def test_a_stale_snapshot_does_not_block_init(self):
        svc.write_snapshot(self.state, {}, tick=1, at="2026-12-21T00:00:00")
        with svc.init_lock(self.state, "lead", now="2026-12-21T01:00:00"):
            pass

    def test_an_exception_inside_the_block_releases_the_lock(self):
        with self.assertRaises(RuntimeError):
            with svc.init_lock(self.state, "lead"):
                raise RuntimeError("init failed")
        self.assertFalse((self.state / "init.lock").exists())

    def test_a_leftover_lock_is_refused_rather_than_broken(self):
        path = svc.lock_path(self.state)
        path.write_text(json.dumps({"holder": "lead", "at": "2026-12-20T00:00:00"}),
                        encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "other", now="2026-12-21T00:00:00"):
                pass
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("lead", caught.exception.detail)
        self.assertIn("remove", caught.exception.detail.lower())

    def test_a_corrupt_snapshot_never_lets_init_take_the_lock(self):
        """B1: an unreadable snapshot means whether a governor runs is unknown."""
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "snapshot.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.SNAPSHOT_UNREADABLE)
        self.assertIn("by hand", caught.exception.detail)
        self.assertFalse(svc.lock_path(self.state).exists())

    def test_a_zero_byte_snapshot_never_lets_init_take_the_lock(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "snapshot.json").write_bytes(b"")
        with self.assertRaises(ifc.InterfaceRefused):
            with svc.init_lock(self.state, "lead"):
                pass

    def test_a_lock_of_the_wrong_shape_names_the_manual_step(self):
        self.state.mkdir(parents=True, exist_ok=True)
        # an empty file is a half-written init: held, not an unreadable record
        cases = {"[]": ifc.SPOOL_UNREADABLE, "": ifc.LOCK_HELD,
                 '"text"': ifc.SPOOL_UNREADABLE,
                 '{"holder": 5}': ifc.SPOOL_UNREADABLE}
        for body, code in cases.items():
            with self.subTest(body=body):
                svc.lock_path(self.state).write_text(body, encoding="utf-8")
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    with svc.init_lock(self.state, "lead"):
                        pass
                self.assertEqual(caught.exception.code, code)
                self.assertIn("remove", caught.exception.detail.lower())
        svc.lock_path(self.state).unlink()

    def test_a_corrupt_lock_file_is_refused(self):
        svc.lock_path(self.state).write_text("not json", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)


if __name__ == "__main__":
    unittest.main()
