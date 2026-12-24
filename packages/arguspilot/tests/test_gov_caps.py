#!/usr/bin/env python3
"""gov/caps.py through the governor's own stores: pause, idle, dead, writer, rename.

The meter, the lease store and the governor are the shipped ones; a reading is
recorded by the test, and every slot goes through the store.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_caps.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase, reading  # noqa: E402

import cap_meter  # noqa: E402
import caps  # noqa: E402
import interfaces as ifc  # noqa: E402
import quota  # noqa: E402

FULL = dict(reading(), provider_in_flight=0, provider_input_tokens=0)


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.governor = self.governor()
        self.meter = self.governor.meter()
        self.meter.record_reading(dict(FULL), at=self.governor.now())

    def gate(self):
        return caps.SlotGate(self.meter)


class Pause(unittest.TestCase):
    """Row 635 and B1: the pause is the reading's, in the same call."""

    def test_the_floor_and_a_class_quota_pause_in_one_call(self):
        below = caps.pause(dict(FULL, free_bytes=quota.DISK_FLOOR - 1))
        self.assertTrue(below.paused)
        self.assertIn("disk_floor", [row["term"] for row in below.reasons])
        over = caps.pause(dict(FULL, wt_bytes=quota.CLASS_CAPS["wt"] + 1))
        self.assertTrue(over.paused)
        self.assertIn("class_quota", [row["term"] for row in over.reasons])
        self.assertFalse(caps.pause(dict(FULL)).paused)

    def test_no_reading_pauses(self):
        decision = caps.pause(None)
        self.assertTrue(decision.paused)
        self.assertEqual(decision.reasons[0]["term"], "reading_missing")


class Slots(Base):
    """AC4 and B7: the meter decides, and a session holds one slot."""

    def test_a_start_above_the_reading_is_refused(self):
        side = self.governor.meter()
        side.record_reading(dict(FULL, ram_bytes=1024 ** 3), at=self.governor.now())
        gate = caps.SlotGate(side)
        gate.take("s7a/lane-a", "session_001", None, 3600)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            gate.take("s7a/lane-a", "session_002", None, 3600)
        self.assertEqual(caught.exception.code, ifc.CAP_EXCEEDED)
        self.assertIn("s7a/lane-a", caught.exception.detail)

    def test_a_second_take_for_one_session_is_the_same_slot(self):
        gate = self.gate()
        first = gate.take("s7a/lane-a", "session_001", None, 3600)
        again = gate.take("s7a/lane-a", "session_001", None, 3600)
        self.assertEqual(first.slot_id, again.slot_id)
        self.assertEqual(len(self.governor.leases().held_slots()), 1)

    def test_a_wake_reuses_by_the_session_lease(self):
        leases = self.governor.leases()
        lease = leases.acquire("session", "start-1", "s7a/lane-a",
                               (ifc.ProcessIdentity.current(),), 3600)
        gate = self.gate()
        first = gate.take("s7a/lane-a", "start-1", None, 3600, lease.lease_id)
        again = gate.take("s7a/lane-a", "another-key", None, 3600, lease.lease_id)
        self.assertEqual(first.slot_id, again.slot_id)


class Idle(Base):
    """AC18: idle gives its slot back, unreadable and running keep theirs."""

    def _hold(self, session):
        self.gate().take("s7a/lane-a", session, None, 3600)

    def test_idle_holds_none_and_unreadable_holds_its_own(self):
        self._hold("session-idle")
        self._hold("session-dark")
        self._hold("session-kept")

        def activity(session):
            if session == "session-idle":
                return {"activity": "idle"}
            if session == "session-kept":
                return {"activity": "idle"}
            raise ifc.InterfaceRefused("SessionHost", "session",
                                       ifc.ADAPTER_UNKNOWN, "no instance")

        body = caps.release_idle(self.governor.leases(), activity,
                                 keep=["session-kept"])
        self.assertEqual([row["session_id"] for row in body["released"]],
                         ["session-idle"])
        self.assertEqual(sorted(row["session_id"] for row in body["kept"]),
                         ["session-dark", "session-kept"])
        self.assertEqual([row["why"] for row in body["kept"]
                          if row["session_id"] == "session-kept"],
                         ["woken this tick"])

    def test_a_working_session_keeps_its_slot(self):
        self._hold("session-work")
        body = caps.release_idle(self.governor.leases(),
                                 lambda sid: {"activity": "busy"})
        self.assertEqual(body["released"], [])
        self.assertEqual(len(self.governor.leases().held_slots()), 1)


class Writer(Base):
    """Row 630: one remote-write holder per repo."""

    def test_a_second_holder_is_refused(self):
        first = caps.remote_write(self.governor.leases(), "example/assignment",
                                  "governor", (ifc.ProcessIdentity.current(),))
        with self.assertRaises(caps.CapsRefused) as caught:
            caps.remote_write(self.governor.leases(), "example/assignment",
                              "other", (ifc.ProcessIdentity.current(),))
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
        self.governor.leases().release(first.lease_id, first.owner_id, "done")
        caps.remote_write(self.governor.leases(), "example/assignment",
                          "other", (ifc.ProcessIdentity.current(),))


class Rename(Base):
    """B7: the slot's own session, from the start key to the host id, one unit."""

    def test_the_rename_refuses_another_key(self):
        lease = self.governor.leases().acquire(
            "session", "start-1", "s7a/lane-a",
            (ifc.ProcessIdentity.current(),), 3600)
        slot = self.gate().take("s7a/lane-a", "start-1", None, 3600,
                                lease.lease_id)
        body = caps.rename_slot(self.governor.leases(), slot.slot_id,
                                "start-1", "session_001")
        self.assertTrue(body["renamed"])
        self.assertEqual([one.session_id for one in
                          self.governor.leases().held_slots()],
                         ["session_001"])
        with self.assertRaises(caps.CapsRefused) as caught:
            caps.rename_slot(self.governor.leases(), slot.slot_id,
                             "not-the-key", "session_002")
        self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)


if __name__ == "__main__":
    unittest.main()
