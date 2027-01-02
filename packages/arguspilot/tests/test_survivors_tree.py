#!/usr/bin/env python3
"""GOV-4#1: the lane's whole session tree is cancelled and read back.

GOV-4 (plan row 59): "Stop is a harness command; verifies 0 processes and tasks
remain"; R20, for a lane in a host session: the host's cancel, then a read-back —
activity idle, no queued prompt left, and none of the processes that ran the
session's turns. SES-1 gives a lane a session and, under it, the sessions of its
subtasks, so the lane's tree is more than its own session.

The reader's cut (`gov/stop.py`: `settled = order(sessions)` ->
`settled = order(sessions)[-1:]`, "keep only the last host session") stayed green
because every named fixture gave a lane exactly one session. This node gives the
lane a tree — an idle parent, a child with a running turn, a grandchild with a
turn, a queued prompt and a process the launcher recorded on the grandchild's
lease — and one operator cancel. Every session of the tree is cancelled and read
back, every queued prompt is aborted by its own id, the recorded process is
ended, and the stop closes quiet only when all of them are; a child the host
cannot read keeps the stop open and is named.

Run: python -m unittest test_survivors_tree -v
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

LANE = "s7a/lane-a"
PARENT = "session_parent"
CHILD = "session_child"
GRANDCHILD = "session_grandchild"
SLEEP = "import time; time.sleep(120)"


class Base(GovCase):
    """A lane's tree: its session, a child under it and a child of that child."""

    until_closed = upkeep_tests.Base.until_closed
    cancel = upkeep_tests.Base.cancel
    answer = upkeep_tests.Base.answer

    def add(self, governor, sid, name, *, parent=None, lane=LANE, lease=None):
        """One session of the tree: the host's session, and the store's row."""
        governor.host.fake.add(sid, name, metadata={"bvh_lane": lane})
        self.conn.execute(
            "INSERT INTO sessions(sid, parent_sid, name, lane, state, lease_id) "
            "VALUES(?, ?, ?, ?, 'active', ?)",
            (sid, parent, name, lane, lease))
        self.conn.commit()
        return sid

    def lease(self, governor, sid):
        """One session lease of the tree, held the way a start holds one."""
        return governor.leases().acquire(
            "session", "%s/%s" % (LANE, sid), "governor/" + LANE,
            (ifc.ProcessIdentity.current(),), 3600)

    def tree(self, governor):
        """The lane's session, a child under it, and a child under that.

        The parent is idle, so a stop that settles only the last session of the
        tree reads an idle host and calls the lane quiet: the work of this fixture
        lives in the sessions under it, where a lane's subtasks run (SES-1).
        """
        # host 2.10.1's own behaviour: a cancel starts the next queued prompt
        governor.host.fake.drop_queue_on_cancel = False
        parent = self.add(governor, PARENT, ">> " + LANE,
                          lease=self.lease(governor, PARENT).lease_id)
        child = self.add(governor, CHILD, ">> >> " + LANE, parent=parent,
                         lease=self.lease(governor, CHILD).lease_id)
        grandchild = self.add(governor, GRANDCHILD, ">> >> >> " + LANE,
                              parent=child,
                              lease=self.lease(governor, GRANDCHILD).lease_id)
        # the subtask's turn, and behind it a queue the host would start at once
        governor.host.prompt(child, "the subtask's work of the lane", "p-child-1")
        governor.host.prompt(grandchild, "the grandchild's work", "p-grand-1")
        governor.host.prompt(grandchild, "the grandchild's queued work",
                             "p-grand-2")
        return parent, child, grandchild

    def stop_row(self, governor, scope=LANE):
        """The newest row of the stop's own episode, as data."""
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' AND "
            "entity_id=? ORDER BY seq DESC LIMIT 1", (scope,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def stop_rows(self, governor, scope=LANE):
        """Every row of the stop's own episode, newest first."""
        out = []
        for row in self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='stop' AND "
                "entity_id=? ORDER BY seq DESC", (scope,)).fetchall():
            try:
                one = json.loads(row[0] or "{}")
            except ValueError:
                continue
            if isinstance(one, dict):
                out.append(one)
        return out

    def cancels(self, governor):
        return [str(one.get("path")) for one in governor.host.fake.requests
                if ":cancel" in str(one.get("path"))]


class WholeTree(Base):
    def test_every_session_of_the_tree_is_cancelled_and_read_back(self):
        governor = self.governor()
        parent, child, grandchild = self.tree(governor)
        lease = self.conn.execute(
            "SELECT lease_id FROM sessions WHERE sid=?",
            (grandchild,)).fetchone()[0]
        sleeper = subprocess.Popen([sys.executable, "-c", SLEEP])
        try:
            tree = ifc.ProcessIdentity(sleeper.pid,
                                       ifc.process_creation_time(sleeper.pid))
            self.assertTrue(stop.alive(tree), "the tree's process never started")
            self.conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
                "VALUES(?, ?, ?, 'tree')",
                (lease, tree.pid, tree.created_at))
            self.conn.commit()
            self.assertTrue(governor.host.fake.sessions[child]["turn"],
                            "the fixture's child has no turn to stop")
            request = self.cancel(governor)
            self.until_closed(governor, seconds=60.0)
            final = self.stop_row(governor)
            sessions = sorted([parent, child, grandchild])
            self.assertEqual(final.get("state"), "closed", final)
            self.assertTrue((final.get("proven") or {}).get("quiet"), final)
            # the read-back is every session of the tree, not the last one
            self.assertEqual(sorted((final.get("readback") or {})), sessions,
                             "the read-back left sessions of the tree out: %r"
                             % (final.get("readback"),))
            self.assertEqual(sorted(final.get("sessions_named") or ()), sessions,
                             final.get("sessions_named"))
            # every session was asked to cancel, and none of them still works
            asked = self.cancels(governor)
            for sid in sessions:
                self.assertTrue([one for one in asked if sid in one],
                                "the cancel never reached %s: %r" % (sid, asked))
                one = governor.host.fake.sessions[sid]
                self.assertEqual(one.get("activity"), "idle",
                                 "%s still works: %r" % (sid, one.get("activity")))
                self.assertEqual(list(one.get("queued") or ()), [],
                                 "%s still has work queued" % (sid,))
                self.assertIsNone(one.get("active"),
                                  "%s still has an active prompt" % (sid,))
                self.assertEqual(((final.get("readback") or {}).get(sid)
                                  or {}).get("activity"), "idle", sid)
                self.assertEqual(((final.get("readback") or {}).get(sid)
                                  or {}).get("queued"), [], sid)
            # the queued prompt of the tree was aborted by its own id
            aborted = [one for row in self.stop_rows(governor)
                       for one in row.get("aborted") or ()
                       if one.get("prompt_id") == "p-grand-2"]
            self.assertTrue(aborted, "the queued prompt of the tree was not "
                                     "aborted: %r" % (self.stop_rows(governor),))
            self.assertEqual(aborted[0].get("sid"), grandchild, aborted)
            self.assertEqual(aborted[0].get("state"), "done", aborted)
            # the process the launcher recorded on the tree's lease is gone and
            # named in the proof
            self.assertFalse(stop.alive(tree),
                             "a process of the tree survived the stop: %r"
                             % (final,))
            self.assertIn(tree.pid,
                          [int(one.get("pid")) for one in
                           final.get("processes_recorded") or ()], final)
            self.assertTrue(self.answer(governor, request).ok)
        finally:
            if sleeper.poll() is None:
                sleeper.kill()
            sleeper.wait(timeout=10)


class Unreadable(Base):
    def test_a_child_that_cannot_be_read_holds_the_stop_and_is_named(self):
        """GOV-4: what cannot be read is held and named, never read as quiet."""
        governor = self.governor()
        _parent, child, _grandchild = self.tree(governor)
        real = governor.host.session

        def session(one, **kwargs):
            if one == child:
                raise ifc.InterfaceRefused("Host", "session",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the host cannot read %s now" % child)
            return real(one, **kwargs)

        governor.host.session = session
        self.addCleanup(lambda: setattr(governor.host, "session", real))
        self.cancel(governor)
        self.until_closed(governor, seconds=60.0)
        final = self.stop_row(governor)
        self.assertEqual(final.get("state"), "given_up",
                         "an unreadable session of the tree was read as quiet: %r"
                         % (final,))
        self.assertFalse((final.get("proven") or {}).get("quiet"), final)
        failures = [str(one) for one in final.get("failures") or ()]
        self.assertTrue([one for one in failures
                         if child in one and "read failed" in one],
                        "the stop does not name the session it could not read: %r"
                        % (failures,))
        self.assertEqual(((final.get("readback") or {}).get(child)
                          or {}).get("read"), "failed", final.get("readback"))


if __name__ == "__main__":
    unittest.main()
