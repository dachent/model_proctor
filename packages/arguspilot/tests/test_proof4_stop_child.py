#!/usr/bin/env python3
"""GOV-4#1: a process the launcher did not record is not a process that is gone.

GOV-4 (plan row 59): "0 processes and tasks remain". The stop reads back the
tree a launcher recorded on the lane's lease -- and also what a recorded root
left behind, which no lease row names. This node gives the read-back exactly
that:

  * the launcher records one live process on the lease (role `tree`), as
    `gov/upkeep.started` reads it;
  * that process starts a **child of its own and exits**, so the recorded root
    is gone before the stop and the child is a live process no row names;
  * the stop, driven by the operator's `cancel` through real ticks, must not
    report the lane quiet: it cannot claim 0 remain while that child lives, and
    it names the child's pid in its failures and gives the stop up;
  * once the child is gone, a second cancel closes quietly -- so the refusal was
    the child's, not a blanket one.

A stop that watches only the recorded rows reports `closed` with the child
still running: every assertion on the first answer goes red.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_stop_child.py" -v
"""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_upkeep as upkeep_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import stop  # noqa: E402

#: The recorded root: it starts a child of its own and exits at once.
ROOT = ("import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time\\ntime.sleep(120)\\n'])\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "time.sleep(0.2)\n")


def last_stop_event(conn):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type='stop' "
        "ORDER BY seq DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row is not None else {}


def stop_rows(conn):
    """Every stop row, newest first (a stop's passes are rows of their own)."""
    out = []
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' "
            "ORDER BY seq DESC").fetchall():
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict):
            out.append(body)
    return out


class Base(GovCase):
    """The upkeep suite's own steps, bound by name (no base outside this file)."""

    lane_with_a_queue = upkeep_tests.Base.lane_with_a_queue
    until_closed = upkeep_tests.Base.until_closed
    cancel = upkeep_tests.Base.cancel
    answer = upkeep_tests.Base.answer
    queued = upkeep_tests.Base.queued

    def record_tree(self, lease_id, process, role="tree"):
        identity = ifc.ProcessIdentity(process.pid,
                                       ifc.process_creation_time(process.pid))
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, ?)",
            (lease_id, identity.pid, identity.created_at, role))
        self.conn.commit()
        return identity

    def lease_of(self, sid):
        return self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                 (sid,)).fetchone()[0]


class UnrecordedChild(Base):
    def test_a_child_the_launcher_did_not_record_keeps_the_stop_open(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        lease_id = self.lease_of(sid)
        # the session itself is quiet: this is about the process, not the turn
        governor.host.fake.finish(sid)
        script = Path(self.roots.tmp) / "root.py"
        pid_file = Path(self.roots.tmp) / "child.pid"
        script.write_text(ROOT, encoding="utf-8", newline="\n")
        root = subprocess.Popen([sys.executable, str(script), str(pid_file)])
        child = None
        try:
            ident = self.record_tree(lease_id, root)
            deadline = time.monotonic() + 60
            while not pid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.is_file(), "the recorded root never started "
                                                 "its child")
            child = int(pid_file.read_text().strip())
            root.wait(timeout=30)
            self.assertFalse(stop.alive(ident),
                             "the recorded root is still alive; the fixture "
                             "needs it gone")
            self.assertTrue(lease_tests_running(child),
                            "the unrecorded child is not running before the "
                            "cancel")
            request = self.cancel(governor, request_id="stop-child-1")
            self.until_closed(governor, seconds=40.0)
            final = last_stop_event(self.conn)
            self.assertEqual(final.get("state"), "given_up",
                             "the stop reported the lane while a process no row "
                             "names was still running: %r" % (final,))
            self.assertFalse((final.get("proven") or {}).get("quiet"), final)
            named = " ".join(str(one)
                             for row in stop_rows(self.conn)
                             for one in row.get("failures") or ())
            self.assertIn(str(child), named,
                          "no pass of the read-back names the unrecorded child "
                          "(%s): %r" % (child, final))
            self.assertNotIn(child, [int(one["pid"]) for one in
                                     final.get("processes_recorded") or ()],
                             "the fixture recorded the child; it must not: %r"
                             % (final,))
            self.assertTrue(self.answer(governor, request).ok)
            # the child is gone: the same lane closes with 0 remain
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(child)],
                           capture_output=True, text=True, timeout=60)
            self.assertFalse(lease_tests_running(child), "the child is still up")
            second = self.cancel(governor, request_id="stop-child-2")
            self.until_closed(governor, seconds=40.0)
            closed = last_stop_event(self.conn)
            self.assertEqual(closed.get("state"), "closed", closed)
            self.assertTrue((closed.get("proven") or {}).get("quiet"), closed)
            self.assertEqual(self.queued(governor, sid), [])
            self.assertTrue(self.answer(governor, second).ok)
        finally:
            if root.poll() is None:
                root.kill()
            root.wait(timeout=10)
            if child is not None:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(child)],
                               capture_output=True, text=True, timeout=60)


def lease_tests_running(pid):
    """Is this pid running? The store's own reading, unreadable counted as up."""
    import lease_store
    return lease_store._running(pid) is not False


if __name__ == "__main__":
    unittest.main()
