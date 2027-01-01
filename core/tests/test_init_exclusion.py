#!/usr/bin/env python3
"""The governor's exclusion inside `state_service.init_lock` (LED-1 R24 r2).

One mutex for a state root: the governor's own (`state_service.GovernorLock`,
re-exported by `gov/tick.py`). `init_lock` takes it before it reads the first
snapshot and with an old one alike, so a governor that is running is refused by
name even when its snapshot is stale or missing, and `now` (the snapshot's
clock override) cannot open the exclusion. An empty lock file is a half-written
init: it is held, not an unreadable record.

`scripts/pin_g0.py`, `ops.restore`, `ops.accept_restore`, `ops.settle` and the
`init` state command all go through this one function.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import interfaces as ifc  # noqa: E402
import state_service as svc  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="init-excl-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.state = self.tmp / "state"
        self.state.mkdir()

    def hold(self):
        lock = svc.GovernorLock(self.state)
        self.assertTrue(lock.acquire(), "the fixture could not take the mutex")
        self.addCleanup(lock.release)
        return lock


class Exclusion(Base):
    def test_a_running_governor_refuses_init_at_a_fresh_root(self):
        """No snapshot yet: the mutex, not the snapshot, is the exclusion."""
        self.hold()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("governor", caught.exception.detail)
        self.assertFalse(svc.lock_path(self.state).exists(),
                         "a refused init wrote its lock file")

    def test_a_running_governor_refuses_init_over_an_old_snapshot(self):
        """An old snapshot says nothing; the mutex does, and `now` cannot open it."""
        svc.write_snapshot(self.state, {}, tick=1,
                           at="2026-12-21T00:00:00")
        self.hold()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead", now="2026-12-21T05:00:00"):
                pass
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("governor", caught.exception.detail)

    def test_a_running_governor_is_named_before_a_corrupt_snapshot(self):
        """The mutex is taken before the snapshot is read."""
        (self.state / "snapshot.json").write_text("{", encoding="utf-8")
        self.hold()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)

    def test_the_block_holds_the_mutex_and_gives_it_back(self):
        with svc.init_lock(self.state, "lead"):
            rival = svc.GovernorLock(self.state)
            self.assertFalse(rival.acquire(),
                             "a governor could start while init held the root")
        after = svc.GovernorLock(self.state)
        self.assertTrue(after.acquire(), "init did not give the mutex back")
        after.release()

    def test_a_refused_snapshot_gives_the_mutex_back(self):
        (self.state / "snapshot.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.SNAPSHOT_UNREADABLE)
        after = svc.GovernorLock(self.state)
        self.assertTrue(after.acquire(), "a refused init kept the mutex")
        after.release()
        self.assertFalse(svc.lock_path(self.state).exists())

    def test_an_empty_lock_file_is_held_not_unreadable(self):
        """A kill between O_CREAT and the write leaves an empty file: held."""
        svc.lock_path(self.state).write_bytes(b"")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with svc.init_lock(self.state, "lead"):
                pass
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("empty", caught.exception.detail)
        self.assertIn("remove", caught.exception.detail.lower())
        # the refused init did not keep the mutex: a person can retry
        after = svc.GovernorLock(self.state)
        self.assertTrue(after.acquire())
        after.release()

    def test_a_fresh_gov_root_is_initialised_when_no_governor_holds_it(self):
        with svc.init_lock(self.state, "lead") as lock:
            self.assertEqual(lock.holder, "lead")
            self.assertTrue(svc.lock_path(self.state).is_file())
        self.assertFalse(svc.lock_path(self.state).exists())


if __name__ == "__main__":
    unittest.main()
