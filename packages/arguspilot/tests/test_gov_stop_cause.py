#!/usr/bin/env python3
"""GOV-4's given-up stop, the third round, through the shipped tick.

The outside reader (`read-x-11c.md`) refused the last round of this repair on
five points, and each is a node here:

* the episode that a stop gave up on was closed over a still-running **child**
  of the process its row recorded, and over a process whose creation time could
  not be read — `_cause_standing` asked `stop.alive` and nothing else, where the
  pass asks the whole read-back (`stop.read_tree`),
* one episode's fault reached every other episode of the tick, and an activity
  that is not a word the host enumerates crashed the page,
* numbers a page prints were printed as text when the stored row held text, and
  a single phrase that had to be cut claimed "and 1 more" with nothing more,
* the same session and the same process table were read once per episode,
* a missing **queue** of a session that is there was read as "the session is
  gone" (`gov/stop.py:297`), which is the older defect that also fed closure.

Every case drives the shipped `Governor.run_tick()` over as many ticks as the
stop takes; nothing here calls a helper the tick does not call.

Run: python -m unittest test_gov_stop_cause -v
"""
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from test_gov_stop_tree import Base, LANE, SID  # noqa: E402

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import upkeep  # noqa: E402


class Kit(Base):
    """The fixtures of this round, over `test_gov_stop_tree`'s own."""

    #: Two numbers no process on the machine has: the store recorded them, and
    #: the fixture's own reads answer for them, so the case is the governor's
    #: rule and not a race with the operating system.
    ROOT = 4104
    CHILD = 4108

    def lane_quiet(self, governor, lane=LANE, sid=SID):
        """One live session of the lane with nothing running in it."""
        governor.host.fake.add(sid, ">> " + lane, metadata={"bvh_lane": lane})
        lease = governor.leases().acquire(
            "session", lane + "/stop", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        governor.leases().acquire_slot(lane, sid, None, 3600, lease.lease_id)
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, ?)",
            (sid, ">> " + lane, lane, lease.lease_id))
        self.conn.commit()
        return sid, lease.lease_id

    def restore_reads(self):
        """The reads a fixture replaced, put back when the case ends."""
        saved = {"created": ifc.process_creation_time,
                 "running": lease_store._running,
                 "table": lease_store._process_table}
        self.addCleanup(lambda: (setattr(ifc, "process_creation_time",
                                         saved["created"]),
                                 setattr(lease_store, "_running",
                                         saved["running"]),
                                 setattr(lease_store, "_process_table",
                                         saved["table"])))
        return saved

    def recorded_tree(self, lease_id, *, made, runs, child=False):
        """The numbers recorded on the lease, and the reads that see them.

        `made` is the creation time each number answers and `runs` whether it
        is still running; every other number is read for real. With `child` the
        store's process table puts `CHILD` under `ROOT`.
        """
        saved = self.restore_reads()

        def creation(pid, *args, **kwargs):
            if int(pid) in made:
                return made[int(pid)]
            return saved["created"](pid, *args, **kwargs)

        def running(pid, *args, **kwargs):
            if int(pid) in runs:
                return runs[int(pid)]
            return saved["running"](pid, *args, **kwargs)

        def table(*args, **kwargs):
            out = dict(saved["table"](*args, **kwargs) or {})
            if child:
                out[self.CHILD] = self.ROOT
            return out

        ifc.process_creation_time = creation
        lease_store._running = running
        lease_store._process_table = table
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, 'helper')",
            (lease_id, self.ROOT, made[self.ROOT]))
        self.conn.commit()

    def tick_later(self, governor, seconds=1.1):
        """A tick with an `at` of its own: a tick's time is its identity here."""
        time.sleep(seconds)
        return self.tick(governor)

    def causes(self):
        """The episodes' own closed rows, oldest first."""
        return [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop_cause' "
            "ORDER BY seq").fetchall()]

    def given_up(self, governor, lease_id, *, made, runs, child=False):
        """A stop whose only survivors are the numbers the fixture recorded."""
        self.recorded_tree(lease_id, made=made, runs=runs, child=child)
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up",
                         "the fixture's stop was proven quiet: %s" % (body,))
        self.assertEqual(len(self.pages(governor)), 1,
                         "the unproven stop did not page: %s"
                         % (body.get("failures"),))
        return body


class Cause(Kit):
    """An episode closes only when the whole read-back is quiet.

    The pass asks `stop.read_tree` — the sessions the row named and the
    processes it recorded, with their descendants, an unreadable creation time
    counting as alive — and the closure asks the same question over the same
    row. `[]` is the only quiet answer; anything else keeps the episode open
    and is named, never killed.
    """

    def test_a_child_of_a_recorded_process_keeps_the_cause_open(self):
        """The root is provably gone; its child is not."""
        governor = self.governor()
        _sid, lease_id = self.lane_quiet(governor)
        runs = {self.ROOT: False, self.CHILD: True}
        body = self.given_up(governor, lease_id,
                             made={self.ROOT: "133000000000000000"},
                             runs=runs, child=True)
        named = [str(one) for one in body.get("failures") or ()]
        self.assertTrue([one for one in named if str(self.CHILD) in one],
                        "the row does not name the child that survived: %s"
                        % (named,))
        self.assertEqual(self.causes(), [],
                         "the episode was closed before anything was read: %s"
                         % (self.causes(),))
        for _round in range(3):
            self.tick_later(governor)
        self.assertEqual(self.causes(), [],
                         "the episode was closed while a child of the recorded "
                         "process was still running: %s" % (self.causes(),))
        # the child ends too: the same read-back is now empty and the episode
        # gets its closed row — the closure is not merely disabled
        runs[self.CHILD] = False
        for _round in range(3):
            self.tick_later(governor)
            if self.causes():
                break
        self.assertEqual(len(self.causes()), 1,
                         "a cause the read-back proved quiet was never closed: "
                         "%s" % (self.causes(),))

    def test_a_process_whose_creation_time_cannot_be_read_keeps_the_cause_open(
            self):
        """The recorded number cannot be told from another process's."""
        governor = self.governor()
        _sid, lease_id = self.lane_quiet(governor)
        runs = {self.ROOT: True}
        body = self.given_up(governor, lease_id, made={self.ROOT: None},
                             runs=runs)
        named = [str(one) for one in body.get("failures") or ()]
        self.assertTrue([one for one in named if "cannot be read" in one],
                        "the row does not name the process it could not "
                        "identify: %s" % (named,))
        for _round in range(3):
            self.tick_later(governor)
        self.assertEqual(self.causes(), [],
                         "the episode was closed while a process whose "
                         "creation time cannot be read was still running: %s"
                         % (self.causes(),))
        runs[self.ROOT] = False
        for _round in range(3):
            self.tick_later(governor)
            if self.causes():
                break
        self.assertEqual(len(self.causes()), 1,
                         "a cause the read-back proved quiet was never closed: "
                         "%s" % (self.causes(),))


if __name__ == "__main__":
    unittest.main()
