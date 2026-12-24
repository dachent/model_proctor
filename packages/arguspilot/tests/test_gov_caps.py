#!/usr/bin/env python3
"""gov/caps.py: the slots, the pause and the one remote-write holder (S7a P2).

AC4 (a start above the reading is refused, naming it), AC18 (an idle retained
session holds no slot; an unreadable activity holds its own), table 5.1 row 619
(the cap follows an injected reading), row 630 (a second remote-write holder is
refused), row 635 (an over-quota write and the disk floor pause in one tick) and
row 675 (a dead tree frees its slot).

The stores are the real ones: `control.db` under a temporary root,
`core/lease_store.py` and `core/cap_meter.py`. Process identities are real
Windows processes this test spawns and kills (4.3a item 6); nothing else on the
machine is touched.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_caps.py" -v
"""
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import cap_meter  # noqa: E402
import caps  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import quota  # noqa: E402

GB = 1024 ** 3
CONFIG = {"lane_peak_bytes": 1 * GB, "provider_max_in_flight": 100,
          "provider_max_input_tokens": 10 ** 9, "tokens_per_lane": 1,
          "max_reading_age_seconds": 600}
LEAF = "import time\ntime.sleep(120)\n"


class ZClock:
    """The meter's and the lease store's one spelling: UTC with a `Z`."""

    def __init__(self, start=(2026, 12, 24, 0, 0, 0)):
        self.now = datetime(*start, tzinfo=timezone.utc)

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, minutes=0):
        self.now += timedelta(minutes=minutes)


def reading(**over):
    row = {"free_bytes": quota.DISK_FLOOR + 5 * quota.WORKTREE_LEASE_BYTES,
           "ram_bytes": 3 * GB, "wt_bytes": 0, "cache_bytes": 0,
           "session_bytes": 0, "provider_in_flight": 0,
           "provider_input_tokens": 0, "provider_credit": None,
           "provider_source": "injected"}
    row.update(over)
    return row


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.zclock = ZClock()
        self.leases = lease_store.LeaseStore(self.roots.db, create=True,
                                             clock=self.zclock)
        self.addCleanup(self.leases.close)
        self.processes = []
        self.addCleanup(self._kill)

    def _kill(self):
        for process in self.processes:
            try:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
            except Exception:
                pass
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except Exception:
                pass

    def meter(self, config=None):
        meter = cap_meter.CapMeter(self.roots.db, self.leases,
                                   config or CONFIG, clock=self.zclock)
        self.addCleanup(meter.close)
        return meter

    def leaf(self):
        script = Path(self.roots.tmp) / ("leaf-%d.py" % len(self.processes))
        script.write_text(LEAF, encoding="utf-8")
        process = subprocess.Popen([sys.executable, "-B", str(script)],
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.processes.append(process)
        time.sleep(0.2)
        return process

    def identity(self, process):
        return ifc.ProcessIdentity(process.pid,
                                   ifc.process_creation_time(process.pid))


class Start(Base):
    """AC4: a start above the reading is refused, and the refusal names it."""

    def test_a_start_above_the_reading_is_refused(self):
        """Red when the start proceeds, or the refusal names no reading."""
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=1 * GB))     # one new start
        decision = meter.decide()
        self.assertEqual(decision.new_starts, 1, decision)
        caps.take_slot(meter, "lane-a", "sess-a", ttl=600)
        with self.assertRaises(caps.CapsRefused) as caught:
            caps.take_slot(meter, "lane-a", "sess-b", ttl=600)
        self.assertEqual(caught.exception.code, ifc.CAP_EXCEEDED)
        detail = caught.exception.detail or ""
        self.assertIn("lane-a", detail)
        self.assertIn("sess-b", detail)
        self.assertIn("1", detail)
        self.assertEqual(len(self.leases.held_slots()), 1)

    def test_no_meter_is_no_start(self):
        """A governor without a meter cannot count a start, so it makes none."""
        with self.assertRaises(caps.CapsRefused) as caught:
            caps.take_slot(None, "lane-a", "sess-a", ttl=600)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)


class Reading(Base):
    """Row 619: the cap follows an injected reading."""

    def test_the_cap_follows_an_injected_reading(self):
        """Red when the cap does not move with the reading in one tick."""
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=1 * GB))
        first = caps.free_dead(meter)["decision"]
        self.assertEqual(first["new_starts"], 1, first)
        meter.record_reading(reading(ram_bytes=4 * GB,
                                     free_bytes=quota.DISK_FLOOR
                                     + 10 * quota.WORKTREE_LEASE_BYTES))
        second = caps.free_dead(meter)["decision"]
        self.assertEqual(second["new_starts"], 4, second)
        self.assertNotEqual(first["reading_id"], second["reading_id"])


class Slots(Base):
    """AC18: idle holds none, unreadable holds its own."""

    def _hold(self, session):
        self.leases.acquire(
            "session", session, "agent", [self.identity(self.leaf())], 3600)
        return self.leases.acquire_slot("lane-a", session, "agent", 3600)

    def test_idle_holds_none_and_unreadable_holds_its_own(self):
        """Red when the idle session keeps a slot, or the unreadable one loses it."""
        idle = self._hold("sess-idle")
        dark = self._hold("sess-dark")

        def activity(session_id):
            if session_id == "sess-idle":
                return {"state": "idle"}
            raise ifc.InterfaceRefused("SessionHost", "activity",
                                       ifc.ADAPTER_UNKNOWN, "no instance")

        body = caps.release_idle(self.leases, activity)
        self.assertEqual([row["session_id"] for row in body["released"]],
                         ["sess-idle"])
        self.assertEqual([row["session_id"] for row in body["kept"]],
                         ["sess-dark"])
        self.assertEqual(body["kept"][0]["why"], "unreadable")
        held = {one.slot_id for one in self.leases.held_slots()}
        self.assertEqual(held, {dark.slot_id})
        self.assertNotIn(idle.slot_id, held)

    def test_a_working_session_keeps_its_slot(self):
        working = self._hold("sess-work")
        body = caps.release_idle(self.leases, lambda sid: {"state": "working"})
        self.assertEqual(body["released"], [])
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [working.slot_id])


class DeadTree(Base):
    """Row 675: a dead tree frees its slot."""

    def test_a_dead_tree_frees_its_slot(self):
        """Red when the slot stays held past the next tick."""
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=1 * GB))
        process = self.leaf()
        self.leases.acquire("session", "sess-dead", "agent",
                            [self.identity(process)], 3600)
        slot = caps.take_slot(meter, "lane-a", "sess-dead", ttl=30)
        process.kill()
        process.wait(timeout=15)
        time.sleep(0.3)
        self.zclock.advance(minutes=1)
        body = caps.free_dead(meter)
        self.assertEqual(body["reclaimed"], [slot.slot_id], body)
        self.assertEqual(self.leases.held_slots(), [])


class Floor(Base):
    """Row 635: the class quota and the disk floor pause in one tick."""

    def test_an_over_quota_write_and_the_disk_floor_pause_in_one_tick(self):
        """Red when the pause lands on the second tick."""
        below = caps.pause(reading(free_bytes=quota.DISK_FLOOR - 1))
        self.assertTrue(below.paused)
        self.assertIn("disk_floor", [row["term"] for row in below.reasons])
        self.assertIn("free_bytes", below.reasons[0])

        over = caps.pause(reading(wt_bytes=quota.CLASS_CAPS["wt"] + 1))
        self.assertTrue(over.paused)
        terms = [row["term"] for row in over.reasons]
        self.assertIn("class_quota", terms)
        self.assertEqual(over.ended_leases, ("wt",))

        clear = caps.pause(reading())
        self.assertFalse(clear.paused)

    def test_a_missing_reading_pauses(self):
        decision = caps.pause(None)
        self.assertTrue(decision.paused)
        self.assertEqual(decision.reasons[0]["term"], "reading_missing")


class RemoteWrite(Base):
    """Row 630: a second remote-write holder is refused."""

    def test_a_second_holder_is_refused(self):
        """Red when two holders exist."""
        holder = caps.remote_write(self.leases, "example/assignment",
                                   "owner-1", [self.identity(self.leaf())])
        self.assertEqual(holder.kind, "remote_write")
        with self.assertRaises(caps.CapsRefused) as caught:
            caps.remote_write(self.leases, "example/assignment", "owner-2",
                              [self.identity(self.leaf())])
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
        self.assertEqual(len([one for one in self.leases.held()
                              if one.kind == "remote_write"]), 1)


if __name__ == "__main__":
    unittest.main()
