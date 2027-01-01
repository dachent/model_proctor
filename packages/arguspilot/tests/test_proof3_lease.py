#!/usr/bin/env python3
"""STO-2#3 and STO-2#4 through the shipped launcher's own end-overdue verb.

STO-2#3: "S10: the same through the shipped launcher" — an expired lease with a
living child is held, one with an unreadable child is held, and one whose child
is dead is reclaimed, each read through `run_lease.py end-overdue`. The reader's
objection was that the pinned launcher nodes exercised contention and target
scope but never an expired lease's children.

STO-2#4: "a process that got the number of a dead one does not hold the lease".
The node records a live pid with a creation time that is not its own (the shape
a reused number leaves) and ends the lease through the same verb: the identity
does not hold it, and the answer says `reclaimed`.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_lease.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (str(_REPO / "core"), str(_PKG)):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import state_schema  # noqa: E402

LEASE = str(_PKG / "run_lease.py")
PY = sys.executable


def clean_env():
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PYTHON")}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-lease-"))
        self.addCleanup(__import__("shutil").rmtree, str(self.tmp), True)
        self.db = self.tmp / "control.db"
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        self.store = lease_store.LeaseStore(self.db, create=True)
        self.addCleanup(self.store.close)

    def spawn(self):
        """A real process, and the identity read while it lives."""
        child = subprocess.Popen([PY, "-c", "import time; time.sleep(120)"])
        self.addCleanup(self._kill, child)
        for _attempt in range(100):
            created = ifc.process_creation_time(child.pid)
            if created:
                break
            time.sleep(0.05)
        return child, ifc.ProcessIdentity(child.pid, created)

    def _kill(self, child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=60)

    def end(self, lease_id, reason="the runner is gone"):
        done = subprocess.run(
            [PY, "-B", str(LEASE), "end-overdue", "--db", str(self.db),
             "--lease", lease_id, "--reason", reason, "--json"],
            capture_output=True, text=True, timeout=120, env=clean_env())
        return done, json.loads(done.stdout)

    def acquire(self, *processes, ttl=0, lane="lane-a"):
        return self.store.acquire("suite", str(self.tree), lane,
                                  processes=processes, ttl_seconds=ttl)


class Children(Base):
    """STO-2#3: living and unreadable hold; dead is reclaimed."""

    def test_a_living_child_holds_the_expired_lease(self):
        _child, live = self.spawn()
        lease = self.acquire(live)
        done, answer = self.end(lease.lease_id)
        self.assertEqual(answer.get("code"), "lease_child_alive", answer)
        self.assertNotEqual(done.returncode, 0, answer)
        self.assertEqual([one.lease_id for one in self.store.held()],
                         [lease.lease_id])

    def test_an_unreadable_child_holds_the_expired_lease(self):
        child, _live = self.spawn()
        lease = self.acquire()
        # the row a kill leaves: the pid is there, its creation time was never
        # read, so a dead process cannot be told from it
        conn = state_schema.open_control(self.db)
        try:
            conn.execute("INSERT INTO lease_processes(lease_id, pid, created_at) "
                         "VALUES(?, ?, NULL)", (lease.lease_id, child.pid))
            conn.commit()
        finally:
            conn.close()
        done, answer = self.end(lease.lease_id)
        self.assertEqual(answer.get("code"), "lease_child_unreadable", answer)
        self.assertNotEqual(done.returncode, 0, answer)
        self.assertEqual([one.lease_id for one in self.store.held()],
                         [lease.lease_id])

    def test_a_dead_child_reclaims_the_expired_lease(self):
        child, dead = self.spawn()
        child.kill()
        child.wait(timeout=60)
        lease = self.acquire(dead)
        done, answer = self.end(lease.lease_id)
        self.assertEqual(done.returncode, 0, answer)
        self.assertEqual(answer.get("state"), "reclaimed", answer)
        self.assertEqual(answer.get("by"), "reclaim", answer)
        self.assertEqual(self.store.held(), [])


class ReusedNumber(Base):
    """STO-2#4: a live pid under a dead process's number is not the child."""

    def test_a_reused_number_does_not_hold_the_lease(self):
        child, _live = self.spawn()
        # the recorded identity carries a creation time this process does not
        # have: the number is reused, the process is not the one recorded
        lease = self.acquire(ifc.ProcessIdentity(child.pid, "1"))
        done, answer = self.end(lease.lease_id)
        self.assertEqual(done.returncode, 0, answer)
        self.assertEqual(answer.get("state"), "reclaimed", answer)
        self.assertEqual(self.store.held(), [])


if __name__ == "__main__":
    unittest.main()


class NextStartThroughTheLauncher(unittest.TestCase):
    """STO-2#3, the launcher's own next acquisition on one tree.

    A run's launcher is killed and its child dies; the lease it left is expired
    and its recorded process is dead. The next shipped `run_lease.py start` on
    the same tree must reclaim that lease and start, not refuse the tree.
    """

    def test_the_next_start_reclaims_a_dead_runs_expired_lease(self):
        import signal
        import test_run_lease as launcher
        with launcher._temp(prefix="proof3-reclaim-") as tmp:
            work = launcher.Harness(tmp)
            work.ready()
            stop = work.root / "stop"
            first = work.cli(work.start_args(ttl="1",
                                             child=work.child(wait=stop)))
            self.assertTrue(launcher.wait_for(work.tree / "marker.json"),
                            "the first run never started")
            marker = work.marker()
            first.kill()
            first.wait(timeout=60)
            try:
                os.kill(int(marker["pid"]), signal.SIGTERM)
            except OSError:
                pass
            time.sleep(2.0)                     # the one-second lease is past
            again = work.cli(work.start_args(
                child=work.child(marker="next.json")))
            out, err = again.communicate(timeout=180)
            self.assertEqual(again.returncode, 0, out + err)
            self.assertIsNotNone(work.marker("next.json"),
                                 "the next start did not run")
