#!/usr/bin/env python3
"""GOV-4#1/#2: the stop leaves 0 processes and tasks, by the host's own answer.

GOV-4 (plan row GOV-4): "Stop is a harness command; verifies 0 processes and
tasks remain. R20: for a lane in a host session stop is the host's cancel for
that session, its agent and its background work, followed by a read-back:
activity idle, no queued prompt left, and none of the processes S3 observed
running that session's turns."

Both nodes drive the shipped cancel request through real ticks of the governor
(upkeep's own `cancel` handler), with a real OS process recorded on the lease
the way a launcher records one:

  * **0 remain** -- the recorded tree is a live sleeper that really runs; after
    the stop closes, it is not alive, the proof names every process the lease
    recorded, and the session's queue is empty. A stop that never handed the
    tree to the killer leaves it running and gives the stop up.
  * **the read-back is the host's** -- the host's HTTP log shows the cancel for
    the session, and the read-back's activity is the fake host's own word. A
    host that answers the cancel but does not honour it (`ignore_cancel`) is
    never quiet: a read-back fabricated as idle would call it quiet.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_stop.py" -v
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_upkeep as upkeep_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import stop  # noqa: E402

SLEEPER = "import time\ntime.sleep(120)\n"


def last_stop_event(conn):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type='stop' "
        "ORDER BY seq DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row is not None else {}


def last_read_back(conn):
    """The newest stop row that carries a read-back (a pass that reached one)."""
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' "
            "ORDER BY seq DESC").fetchall():
        body = json.loads(row[0] or "{}")
        if body.get("readback"):
            return body
    return {}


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


class ZeroRemain(Base):
    def test_the_stop_leaves_no_process_and_no_task(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=True)
        lease_id = self.lease_of(sid)
        sleeper = subprocess.Popen([sys.executable, "-c", SLEEPER])
        try:
            ident = self.record_tree(lease_id, sleeper)
            self.assertTrue(stop.alive(ident), "the sleeper never started")
            self.assertTrue(self.queued(governor, sid),
                            "the fixture has no queued task")
            request = self.cancel(governor)
            self.until_closed(governor, seconds=20.0)
            final = last_stop_event(self.conn)
            self.assertEqual(final.get("state"), "closed", final)
            self.assertTrue((final.get("proven") or {}).get("quiet"), final)
            self.assertFalse(stop.alive(ident),
                             "the recorded tree survived the stop: %r" % (final,))
            rows = [dict(one) for one in self.conn.execute(
                "SELECT pid, created_at, role FROM lease_processes "
                "WHERE lease_id=?", (lease_id,)).fetchall()]
            remaining = [one for one in rows
                         if str(one["role"] or "").strip().casefold()
                         not in ("", "governor", "host")
                         and stop.alive(ifc.ProcessIdentity(one["pid"],
                                                            one["created_at"]))]
            self.assertEqual(remaining, [], "a process of the tree remains")
            self.assertEqual(self.queued(governor, sid), [],
                             "a task of the session remains")
            readback = final.get("readback") or {}
            self.assertEqual((readback.get(sid) or {}).get("queued"), [],
                             readback.get(sid))
            self.assertEqual((readback.get(sid) or {}).get("activity"), "idle",
                             readback.get(sid))
            named = [int(one["pid"]) for one in final.get("processes_recorded")
                     or ()]
            self.assertEqual(sorted(named),
                             sorted(int(one["pid"]) for one in rows
                                    if str(one["role"] or "").strip().casefold()
                                    not in ("", "governor", "host")),
                             "the proof does not name every process the lease "
                             "recorded: %r" % (final,))
            self.assertTrue(self.answer(governor, request).ok)
        finally:
            if sleeper.poll() is None:
                sleeper.kill()
            sleeper.wait(timeout=10)


class HostReadBack(Base):
    def cancels(self, governor, sid):
        return [one for one in governor.host.fake.requests
                if ":cancel" in str(one.get("path")) and sid in
                str(one.get("path"))]

    def test_the_cancel_goes_to_the_host_and_the_read_back_is_its_answer(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=True)
        # a host that drops its queue on the cancel (2.10.1's other answer): the
        # session's own state stops moving, so the read-back can be compared
        # with the host after the fact
        governor.host.fake.drop_queue_on_cancel = True
        request = self.cancel(governor)
        self.until_closed(governor, seconds=20.0)
        final = last_stop_event(self.conn)
        self.assertEqual(final.get("state"), "closed", final)
        self.assertTrue(self.cancels(governor, sid),
                        "the host was never asked to cancel the session: %r"
                        % (governor.host.fake.requests[-10:],))
        readback = (final.get("readback") or {}).get(sid) or {}
        log = governor.host.fake.requests
        last_cancel = max(index for index, one in enumerate(log)
                          if ":cancel" in str(one.get("path"))
                          and sid in str(one.get("path")))
        after = [one for one in log[last_cancel + 1:]
                 if str(one.get("method", "GET")).upper() == "GET"
                 and str(one.get("path")).startswith("/api/v1/sessions")]
        self.assertTrue(after,
                        "the read-back never asked the host again after the "
                        "cancel: %r" % (log[last_cancel:],))
        self.assertEqual(readback.get("queued"), [], readback)
        self.assertFalse(readback.get("active"), readback)
        self.assertTrue(self.answer(governor, request).ok)

    def test_a_host_that_does_not_honour_the_cancel_is_never_quiet(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        governor.host.fake.ignore_cancel = True
        request = self.cancel(governor)
        self.until_closed(governor, seconds=20.0)
        final = last_stop_event(self.conn)
        self.assertEqual(final.get("state"), "given_up", final)
        self.assertTrue(self.cancels(governor, sid),
                        "the cancel never reached the host")
        readback = (last_read_back(self.conn).get("readback") or {}).get(sid) or {}
        self.assertEqual(readback.get("activity"),
                         governor.host.fake.sessions[sid]["activity"],
                         "the read-back is the host's own answer: %r" % (readback,))
        self.assertNotEqual(readback.get("activity"), "idle",
                            "the host still runs the turn, so the read-back is "
                            "not idle: %r" % (final,))
        self.assertFalse((final.get("proven") or {}).get("quiet"), final)
        self.assertTrue(self.answer(governor, request).ok)


if __name__ == "__main__":
    unittest.main()
