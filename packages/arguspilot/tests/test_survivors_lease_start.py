#!/usr/bin/env python3
"""STO-2#3: an expired lease whose child still lives is not reclaimed.

STO-2 (plan 5.1, Sprint 2026-12 R23): "an expired lease with a living or
unreadable child is held and with none is reclaimed"; S10's half: "the same
through the shipped launcher". `const` clause 55/61: a run's lease is what keeps
a second run out of the tree while the first may still be working.

The named launcher nodes (`test_run_lease.Launcher`) cover contention and target
scope; the reader's finding was that no **next start** met an expired lease whose
child still lives or cannot be read, so a start that reclaimed it anyway stayed
green. This node drives the shipped `run_lease.py start` twice on one tree:

  * the first launcher is killed and its child is left running, so the lease it
    held is expired and its recorded process is alive: the next start is refused
    (`lease_held`, nothing started), the lease stays held, and no second run's
    marker appears;
  * the recorded identity cannot be read (its creation time was never read): the
    same refusal, for the unreadable child;
  * once the child is gone (and the row readable again) the same start reclaims
    the lease and runs — so each refusal was the child's, not a blanket one.

Run: python -m unittest test_survivors_lease_start -v
"""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (str(_REPO / "core"), str(_PKG), str(_HERE)):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import state_schema  # noqa: E402
import test_run_lease as launcher  # noqa: E402


def kill_tree(pid):
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))],
                   capture_output=True, text=True, timeout=60)


class NextStart(unittest.TestCase):
    """One tree, one killed launcher, and the next shipped start on it."""

    def setUp(self):
        self._temp = launcher._temp(prefix="survivor-lease-")
        self.root = self._temp.__enter__()
        self.addCleanup(self._temp.__exit__, None, None, None)
        self.work = launcher.Harness(self.root)
        self.work.ready()
        self.stop = self.root / "stop"
        self.child_pid = None
        self.addCleanup(self._kill_child)

    def _kill_child(self):
        if self.child_pid is not None:
            kill_tree(self.child_pid)
            launcher.wait_until(lambda: launcher.dead(self.child_pid),
                                timeout=60.0)

    def launch_a_run(self):
        """A real run through the shipped launcher; its child outlives it."""
        first = self.work.cli(self.work.start_args(ttl="1",
                                                  child=self.work.child(
                                                      wait=self.stop)))
        self.assertTrue(launcher.wait_for(self.work.tree / "marker.json"),
                        "the first run never started")
        marker = self.work.marker()
        self.child_pid = int(marker["pid"])
        first.kill()
        first.communicate(timeout=60)
        # the one-second lease is past, and the child of the run still lives
        time.sleep(2.0)
        self.assertTrue(ifc.process_creation_time(self.child_pid) is not None,
                        "the run's child died with its launcher; the fixture "
                        "needs it alive")
        return marker

    def start_again(self, marker="next.json"):
        """The next shipped start on the same tree; (returncode, answer)."""
        again = self.work.cli(self.work.start_args(
            child=self.work.child(marker=marker)))
        out, err = again.communicate(timeout=180)
        try:
            answer = json.loads(out)
        except ValueError:
            self.fail("the start answered no JSON: %r %r" % (out, err))
        return again.returncode, answer

    def held(self):
        store = self.work.store()
        try:
            return [one for one in store.held()]
        finally:
            store.close()

    def assert_refused(self, code, answer, marker):
        self.assertNotEqual(code, 0, answer)
        self.assertEqual(answer.get("code"), ifc.LEASE_HELD, answer)
        self.assertFalse(answer.get("started"), answer)
        self.assertIsNone(self.work.marker(marker),
                          "the next start ran while the run's child was still "
                          "there: %r" % (answer,))
        self.assertEqual(len(self.held()), 1,
                         "the expired lease was reclaimed under a living child")

    def test_a_living_child_holds_the_expired_lease_against_the_next_start(self):
        self.launch_a_run()
        code, answer = self.start_again()
        self.assert_refused(code, answer, "next.json")
        # nothing withdrawn: the child of the first run is still the one working
        self.assertFalse(launcher.dead(self.child_pid),
                         "the refusal ended the run's child")
        kill_tree(self.child_pid)
        self.assertTrue(launcher.wait_until(lambda: launcher.dead(
            self.child_pid), timeout=60.0), "the child did not end")
        code, answer = self.start_again()
        self.assertEqual(code, 0, answer)
        self.assertIsNotNone(self.work.marker("next.json"),
                             "the next start did not run once the child was gone")

    def test_an_unreadable_child_holds_the_expired_lease_against_the_next_start(
            self):
        self.launch_a_run()
        conn = state_schema.open_control(self.work.db)
        try:
            row = conn.execute(
                "SELECT created_at FROM lease_processes WHERE pid=?",
                (self.child_pid,)).fetchone()
            self.assertIsNotNone(row, "the run recorded no process on its lease")
            created = row["created_at"]
            self.assertIsNotNone(created, "the recorded identity was already "
                                          "unreadable")
            conn.execute("UPDATE lease_processes SET created_at=NULL "
                         "WHERE pid=?", (self.child_pid,))
            conn.commit()
        finally:
            conn.close()
        code, answer = self.start_again()
        self.assert_refused(code, answer, "next.json")
        # the row is readable again and the child is gone: the lease is
        # reclaimed, and the same start runs
        conn = state_schema.open_control(self.work.db)
        try:
            conn.execute("UPDATE lease_processes SET created_at=? WHERE pid=?",
                         (created, self.child_pid))
            conn.commit()
        finally:
            conn.close()
        kill_tree(self.child_pid)
        self.assertTrue(launcher.wait_until(lambda: launcher.dead(
            self.child_pid), timeout=60.0), "the child did not end")
        code, answer = self.start_again()
        self.assertEqual(code, 0, answer)
        self.assertIsNotNone(self.work.marker("next.json"),
                             "the next start did not run once the child was gone")


if __name__ == "__main__":
    unittest.main()
