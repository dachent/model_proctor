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

    def test_a_corrupt_lock_file_is_refused(self):
        svc.lock_path(self.state).write_text("not json", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.SPOOL_UNREADABLE)


if __name__ == "__main__":
    unittest.main()
