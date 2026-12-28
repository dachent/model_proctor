#!/usr/bin/env python3
"""core/cap_meter.py: the dynamic cap (GOV-6, S2 leg) and its slot requests.

The formula ruling of round 2: `new_starts = min(terms)` is capacity **left**
with the running agents already in it; a request is granted only while the
starts used under the reading (`pending` plus every slot taken since it) are
below it; `cap` is the held slots that are not pending plus the new starts. The
sweep frees a slot only through the lease store's own walk, or because the
session lease was reclaimed, and reports what it cannot decide.

Every store is a `control.db` under a temporary directory; nothing touches a
real governor root, this machine's running loop or the network. Process
identities are real Windows processes this test spawns and kills (4.3a item 6).

Run: python -m unittest core.tests.test_cap_meter -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import cap_meter  # noqa: E402
import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import quota  # noqa: E402
import state_schema  # noqa: E402

GB = 1024 ** 3
ENV_KEYS = ("BVH_PATH_WT", "BVH_PATH_CACHE", "BVH_ROOT", "BVH_PATH_HARNESS_ROOT")

LEAF = "import time\ntime.sleep(300)\n"

CONFIG = {
    "lane_peak_bytes": 1 * GB,
    "provider_max_in_flight": 100,
    "provider_max_input_tokens": 10 ** 9,
    "tokens_per_lane": 1,
    "max_reading_age_seconds": 60,
}

CHILD = '''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import cap_meter
import interfaces as ifc
import lease_store
db, index, start = sys.argv[2], sys.argv[3], float(sys.argv[4])
config, now = json.loads(sys.argv[5]), sys.argv[6]
leases = lease_store.LeaseStore(db)
meter = cap_meter.CapMeter(db, leases, config)
try:
    while time.time() < start:
        time.sleep(0.002)
    try:
        slot = meter.request_slot("lane-a", "sess-" + index, "agent", 600,
                                  now=now)
        print(json.dumps({"outcome": "granted", "slot": slot.slot_id}))
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"outcome": "refused", "code": exc.code}))
finally:
    meter.close()
    leases.close()
'''


def force_remove(path):
    import shutil
    try:
        shutil.rmtree(str(path), ignore_errors=False)
    except OSError:
        shutil.rmtree(str(path), ignore_errors=True)


class Clock:
    """The injected clock, in the one format the lease store also writes."""

    def __init__(self, start=(2026, 12, 21, 0, 0, 0)):
        self.now = datetime(*start, tzinfo=timezone.utc)

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, minutes=0, hours=0, seconds=0):
        self.now += timedelta(minutes=minutes, hours=hours, seconds=seconds)


def reading(**over):
    """A complete reading whose terms are known: 3 new starts unless moved."""
    row = {
        "free_bytes": quota.DISK_FLOOR + 5 * quota.WORKTREE_LEASE_BYTES,
        "ram_bytes": 3 * GB,
        "wt_bytes": 0,
        "cache_bytes": 0,
        "session_bytes": 0,
        "provider_in_flight": 0,
        "provider_input_tokens": 0,
        "provider_credit": None,
        "provider_source": "injected",
    }
    row.update(over)
    return row


class MeterCase(unittest.TestCase):
    """One store per test, one clock shared by the meter and the lease store."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cap-meter-"))
        self.addCleanup(force_remove, self.tmp)
        self.db = self.tmp / "control.db"
        self.root = self.tmp / "harness"
        for folder in (self.root / "wt", self.root / "cache"):
            folder.mkdir(parents=True)
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
        os.environ["BVH_ROOT"] = str(self.root)
        os.environ["BVH_PATH_HARNESS_ROOT"] = str(self.root)
        os.environ["BVH_PATH_WT"] = str(self.root / "wt")
        os.environ["BVH_PATH_CACHE"] = str(self.root / "cache")
        self.addCleanup(self._restore_env)
        self.clock = Clock()
        self.leases = lease_store.LeaseStore(self.db, create=True,
                                             clock=self.clock)
        self.addCleanup(self.leases.close)
        self.processes = []
        self.addCleanup(self._kill_processes)

    def _restore_env(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _kill_processes(self):
        for process in self.processes:
            try:
                if process.poll() is None:
                    subprocess.run(["taskkill", "/PID", str(process.pid),
                                    "/T", "/F"], capture_output=True)
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except Exception:
                pass
            if process.stdout is not None:
                process.stdout.close()

    def meter(self, config=None, clock=None):
        meter = cap_meter.CapMeter(self.db, self.leases,
                                   CONFIG if config is None else config,
                                   clock=clock or self.clock)
        self.addCleanup(meter.close)
        return meter

    def spawn(self, name, body):
        path = self.tmp / ("proc-{0}.py".format(name))
        path.write_text(body, encoding="utf-8")
        process = subprocess.Popen([sys.executable, str(path)],
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True)
        self.processes.append(process)
        return process

    def conn(self):
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        return conn

    def slot(self, session, ttl=600):
        return self.leases.acquire_slot("lane-a", session, "agent", ttl)


class Readings(MeterCase):
    """GOV-6: the cap follows the readings and never a missing or stale one."""

    def _decisions(self):
        return self.conn().execute(
            "SELECT * FROM cap_decisions ORDER BY rowid").fetchall()

    def test_injected_readings_change_the_cap_in_one_tick(self):
        meter = self.meter()
        first = meter.record_reading(reading(ram_bytes=1 * GB))
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 1)
        self.assertEqual(tick.decision.new_starts, 1)
        self.assertFalse(tick.decision.paused)
        self.assertEqual(tick.decision.reading_id, first)

        second = meter.record_reading(reading(ram_bytes=2 * GB))
        tick = meter.tick()
        self.assertEqual((tick.decision.cap, tick.decision.new_starts), (2, 2))
        self.assertEqual(tick.decision.reading_id, second)

        third = meter.record_reading(
            reading(ram_bytes=4 * GB,
                    wt_bytes=quota.CLASS_CAPS["wt"]
                    - 1 * quota.WORKTREE_LEASE_BYTES))
        tick = meter.tick()
        self.assertEqual((tick.decision.cap, tick.decision.new_starts), (1, 1))

        rows = self._decisions()
        self.assertEqual([row["cap"] for row in rows], [1, 2, 1])
        self.assertEqual(rows[-1]["reading_id"], third)

    def test_a_missing_reading_never_raises_the_cap(self):
        meter = self.meter()
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_missing")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 30)
        self.assertEqual(caught.exception.code, ifc.CAP_EXCEEDED)

    def test_a_stale_reading_never_raises_the_cap(self):
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=3 * GB))
        self.assertEqual(meter.decide().cap, 3)
        self.clock.advance(seconds=121)
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_stale")

    def test_a_reading_from_the_future_pauses(self):
        meter = self.meter()
        ahead = (self.clock.now + timedelta(seconds=120)).strftime(
            cap_meter.TIME_FORMAT)
        meter.record_reading(reading(ram_bytes=9 * GB), at=ahead)
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_from_the_future")

    def test_an_unreadable_reading_pauses(self):
        meter = self.meter()
        self.conn().execute(
            "INSERT INTO cap_readings(id, at, free_bytes, ram_bytes, wt_bytes, "
            "cache_bytes, session_bytes, provider_in_flight, "
            "provider_input_tokens, provider_credit, provider_source, "
            "incomplete) VALUES('bad', 'yesterday', 1, 1, 0, 0, 0, 0, 0, NULL, "
            "'injected', 0)")
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_unreadable")

    def test_an_incomplete_reading_never_raises_the_cap(self):
        meter = self.meter()
        stored = meter.record_reading(
            reading(free_bytes=quota.DISK_FLOOR + 9 * quota.WORKTREE_LEASE_BYTES,
                    ram_bytes=9 * GB, wt_bytes=None))
        flag = self.conn().execute(
            "SELECT incomplete FROM cap_readings WHERE id=?", (stored,)
        ).fetchone()[0]
        self.assertEqual(flag, 1)
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_incomplete")

    def test_a_reading_written_during_the_decision_is_reobserved(self):
        """The reading is re-read inside the write's transaction, not before it."""
        meter = self.meter()
        first = meter.record_reading(reading(ram_bytes=1 * GB))
        stale = meter._latest()
        second = meter.record_reading(reading(ram_bytes=3 * GB))
        real = meter._latest
        seen = {"calls": 0}

        def observed_once_then_real():
            seen["calls"] += 1
            if seen["calls"] == 1:
                self.assertEqual(stale[2]["id"], first)
                return stale
            return real()

        meter._latest = observed_once_then_real
        decision = meter.decide()
        self.assertEqual(decision.reading_id, second)
        self.assertEqual(decision.cap, 3)
        self.assertEqual(self._decisions()[-1]["reading_id"], second)

    def test_the_disk_floor_pauses_in_one_tick(self):
        meter = self.meter()
        meter.record_reading(reading(free_bytes=quota.DISK_FLOOR,
                                     ram_bytes=9 * GB))
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertEqual(tick.decision.new_starts, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "disk_floor")

    def test_the_disk_term_counts_only_space_above_the_floor(self):
        meter = self.meter()
        meter.record_reading(
            reading(free_bytes=quota.DISK_FLOOR + quota.WORKTREE_LEASE_BYTES,
                    ram_bytes=9 * GB))
        decision = meter.decide()
        self.assertEqual(decision.terms["disk"]["slots"], 1)
        self.assertEqual(decision.new_starts, 1)

    def test_an_over_quota_cache_class_pauses_and_refuses(self):
        meter = self.meter()
        meter.record_reading(
            reading(cache_bytes=quota.CLASS_CAPS["cache"] + 1,
                    ram_bytes=9 * GB,
                    free_bytes=quota.DISK_FLOOR
                    + 9 * quota.WORKTREE_LEASE_BYTES))
        decision = meter.decide()
        self.assertTrue(decision.paused)
        self.assertEqual(decision.cap, 0)
        self.assertEqual(decision.new_starts, 0)
        self.assertGreater(decision.terms["capacity_left"], 0)
        self._assert_reason(decision, "class_quota")
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "sess-a", "agent", 30)

    def test_an_exhausted_provider_credit_is_zero_slots(self):
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=9 * GB, provider_credit="0"))
        decision = meter.decide()
        self.assertEqual(decision.new_starts, 0)
        self._assert_reason(decision, "provider_exhausted")

    def test_a_negative_credit_is_exhausted(self):
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=9 * GB, provider_credit="-2.5"))
        decision = meter.decide()
        self.assertEqual(decision.new_starts, 0)
        self._assert_reason(decision, "provider_exhausted")

    def test_an_unparsable_credit_closes_the_term(self):
        meter = self.meter()
        self.conn().execute(
            "INSERT INTO cap_readings(id, at, free_bytes, ram_bytes, wt_bytes, "
            "cache_bytes, session_bytes, provider_in_flight, "
            "provider_input_tokens, provider_credit, provider_source, "
            "incomplete) VALUES('nan', ?, ?, ?, 0, 0, 0, 0, 0, 'nan', "
            "'injected', 0)",
            (self.clock(), quota.DISK_FLOOR + 9 * quota.WORKTREE_LEASE_BYTES,
             9 * GB))
        decision = meter.decide()
        self.assertEqual(decision.new_starts, 0)
        self._assert_reason(decision, "provider_exhausted")

    def test_an_unreported_credit_holds_nothing(self):
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=2 * GB, provider_credit=None))
        self.assertEqual(meter.decide().new_starts, 2)

    def test_the_provider_terms_limit_the_cap(self):
        meter = self.meter(dict(CONFIG, provider_max_in_flight=2,
                                provider_max_input_tokens=10,
                                tokens_per_lane=4))
        meter.record_reading(reading(ram_bytes=9 * GB, provider_in_flight=1,
                                     provider_input_tokens=0))
        self.assertEqual(meter.decide().new_starts, 1)
        meter.record_reading(reading(ram_bytes=9 * GB, provider_in_flight=0,
                                     provider_input_tokens=6))
        self.assertEqual(meter.decide().new_starts, 1)

    def test_a_bad_reading_is_refused_before_it_is_stored(self):
        meter = self.meter()
        for bad in ({"ram_bytes": -1}, {"ram_bytes": True},
                    {"ram_bytes": "12"}, {"free_bytes": 1.5},
                    {"nonsense": 1}, {"provider_credit": "unknown"},
                    {"ram_bytes": 2 ** 63}):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    meter.record_reading(reading(**bad))
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM cap_readings").fetchone()[0], 0)

    def test_a_bad_config_refuses_the_meter(self):
        for key in cap_meter.REQUIRED_CONFIG:
            with self.subTest(key=key):
                config = dict(CONFIG)
                config.pop(key)
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    cap_meter.CapMeter(self.db, self.leases, config,
                                       clock=self.clock)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        for bad in ({"lane_peak_bytes": 0}, {"lane_peak_bytes": True},
                    {"tokens_per_lane": -1}, {"max_reading_age_seconds": 0},
                    {"busy_timeout_ms": 0}, {"lane_peak_byte": 1},
                    {"settle_seconds": float("nan")},
                    {"settle_seconds": float("inf")},
                    {"settle_seconds": -1},
                    {"settle_seconds": "300"},
                    {"lock_timeout_seconds": float("nan")},
                    {"lock_timeout_seconds": float("inf")}):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused):
                    cap_meter.CapMeter(self.db, self.leases,
                                       dict(CONFIG, **bad), clock=self.clock)

    def test_settle_above_a_day_is_refused(self):
        for bad in (86401, 10 ** 14, 1e300):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    cap_meter.CapMeter(self.db, self.leases,
                                       dict(CONFIG, settle_seconds=bad),
                                       clock=self.clock)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_a_meter_on_another_store_refuses(self):
        other = lease_store.LeaseStore(self.tmp / "other.db", create=True,
                                       clock=self.clock)
        self.addCleanup(other.close)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            cap_meter.CapMeter(self.db, other, CONFIG, clock=self.clock)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def _assert_reason(self, decision, name):
        self.assertIn(name, [reason.get("reason")
                             for reason in decision.reasons], decision.reasons)


class Terms(MeterCase):
    """The formula ruling: capacity left, pending, and no give-back."""

    def _reading(self, starts):
        self.clock.advance(seconds=1)
        return self.meter().record_reading(
            reading(ram_bytes=starts * GB,
                    free_bytes=quota.DISK_FLOOR
                    + max(starts, 1) * quota.WORKTREE_LEASE_BYTES))

    def test_capacity_left_plus_running_agents_is_the_cap(self):
        for index in range(4):
            self.slot("old-%d" % index)
        self.clock.advance(seconds=301)
        meter = self.meter()
        self._reading(4)
        decision = meter.decide()
        self.assertEqual(decision.terms["slots"]["held_not_pending"], 4)
        self.assertEqual(decision.terms["slots"]["pending"], 0)
        self.assertEqual(decision.new_starts, 4)
        self.assertEqual(decision.cap, 8)
        self.assertFalse(decision.paused)
        for index in range(4):
            meter.request_slot("lane-a", "new-%d" % index, "agent", 600)
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "new-4", "agent", 600)
        self.assertEqual(len(self.leases.held_slots()), 8)

    def test_pending_slots_reduce_the_starts_allowed(self):
        for index in range(2):
            self.slot("pending-%d" % index)
        meter = self.meter()
        self._reading(4)
        decision = meter.decide()
        self.assertEqual(decision.terms["slots"]["pending"], 2)
        self.assertEqual(decision.cap, 4)
        for index in range(2):
            meter.request_slot("lane-a", "new-%d" % index, "agent", 600)
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "new-2", "agent", 600)

    def test_a_freed_slot_gives_nothing_back_until_the_next_reading(self):
        meter = self.meter()
        self._reading(1)
        first = meter.request_slot("lane-a", "sess-a", "agent", 600)
        self.leases.release_slot(first.slot_id, "sess-a")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertEqual(caught.exception.code, ifc.CAP_EXCEEDED)
        self._reading(1)
        meter.request_slot("lane-a", "sess-b", "agent", 600)

    def test_the_provider_maximum_reaches_that_many_agents_over_readings(self):
        meter = self.meter(dict(CONFIG, provider_max_in_flight=4))
        self._reading(9)
        for index in range(4):
            meter.request_slot("lane-a", "sess-%d" % index, "agent", 600)
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "sess-4", "agent", 600)
        self.clock.advance(seconds=301)
        meter.record_reading(
            reading(ram_bytes=9 * GB,
                    free_bytes=quota.DISK_FLOOR
                    + 9 * quota.WORKTREE_LEASE_BYTES,
                    provider_in_flight=4))
        decision = meter.decide()
        self.assertEqual(decision.new_starts, 0)
        self.assertFalse(decision.paused)
        self.assertEqual(decision.cap, 4)
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "sess-5", "agent", 600)

    def test_ended_slots_from_the_future_do_not_count(self):
        meter = self.meter()
        self._reading(1)
        self.clock.advance(hours=6)
        for index in range(3):
            slot = self.slot("future-%d" % index)
            self.leases.release_slot(slot.slot_id, "future-%d" % index)
        self.clock.advance(hours=-6)
        self._reading(1)
        meter.request_slot("lane-a", "now-1", "agent", 600)
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "now-2", "agent", 600)

    def test_old_ended_rows_do_not_count(self):
        conn = self.conn()
        conn.executemany(
            "INSERT INTO slot_leases(id, lane, session_id, taken_at, state) "
            "VALUES(?, 'lane-a', ?, '2026-01-01T00:00:00Z', 'released')",
            [("old-%d" % index, "sess-old-%d" % index)
             for index in range(200)])
        meter = self.meter()
        self._reading(2)
        meter.request_slot("lane-a", "new-a", "agent", 600)
        meter.request_slot("lane-a", "new-b", "agent", 600)
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "new-c", "agent", 600)

    def test_a_slot_with_an_unreadable_or_future_taken_at_is_pending(self):
        self.conn().execute(
            "INSERT INTO slot_leases(id, lane, session_id, agent, taken_at, "
            "ends_at, state) VALUES('bad-time', 'lane-a', 'sess-x', 'agent', "
            "'not-a-time', NULL, 'held')")
        future = (self.clock.now + timedelta(hours=1)).strftime(
            cap_meter.TIME_FORMAT)
        self.conn().execute(
            "INSERT INTO slot_leases(id, lane, session_id, agent, taken_at, "
            "ends_at, state) VALUES('future', 'lane-a', 'sess-y', 'agent', ?, "
            "NULL, 'held')", (future,))
        meter = self.meter()
        self._reading(2)
        decision = meter.decide()
        self.assertEqual(decision.terms["slots"]["pending"], 2)
        self.assertEqual(decision.terms["slots"]["held_not_pending"], 0)
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "sess-z", "agent", 600)


class SameSecond(MeterCase):
    """GOV-6 (S3-O19): the reading, not the second, orders a start.

    Two ticks can fall in one second and record two readings with one `at`. A
    slot taken by the first tick and ended again — the lane was lost and the
    settle freed it — is *before* the second reading even though
    `taken_at == reading_at`. Charging it refused the replacement start of a
    lane lost and restarted inside one second on GitHub's runner, where the
    ticks of `test_gov_seat_change` share a second; the slot records the reading
    it was taken under, so the order is a fact and not a guess.
    """

    def _reading(self, meter, starts):
        """A fresh reading in the clock's current second (the clock does not move)."""
        return meter.record_reading(
            reading(ram_bytes=starts * GB,
                    free_bytes=quota.DISK_FLOOR
                    + max(starts, 1) * quota.WORKTREE_LEASE_BYTES))

    def test_an_ended_start_in_the_readings_own_second_does_not_eat_the_cap(self):
        meter = self.meter(dict(CONFIG, provider_max_in_flight=1))
        self._reading(meter, 1)
        first = meter.request_slot("lane-a", "sess-a", "agent", 600)
        self.leases.release_slot(first.slot_id, "sess-a")
        self._reading(meter, 1)               # a new reading, the same second
        second = meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertTrue(second.slot_id, second)
        self.assertEqual([slot.session_id for slot in self.leases.held_slots()],
                         ["sess-b"])

    def test_a_held_start_in_the_readings_own_second_still_eats_the_cap(self):
        meter = self.meter(dict(CONFIG, provider_max_in_flight=1))
        self._reading(meter, 1)
        meter.request_slot("lane-a", "sess-a", "agent", 600)
        self._reading(meter, 1)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertEqual(caught.exception.code, ifc.CAP_EXCEEDED)
        self.assertEqual([slot.session_id for slot in self.leases.held_slots()],
                         ["sess-a"])


class Store(MeterCase):
    """A store that cannot be used refuses; no raw error escapes."""

    def test_a_closed_store_refuses(self):
        meter = self.meter()
        meter.close()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.tick()
        self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_busy_store_is_lock_held(self):
        meter = self.meter(dict(CONFIG, busy_timeout_ms=100))
        other = self.conn()
        other.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                meter.record_reading(reading())
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        finally:
            other.execute("ROLLBACK")

    def test_a_busy_store_while_sweeping_is_lock_held(self):
        meter = self.meter(dict(CONFIG, busy_timeout_ms=100))
        meter.record_reading(reading())
        self.slot("sess-busy", ttl=600)
        # a session lease granted AFTER the slot and already reclaimed proves
        # this slot's agent gone; its release is a write, and a busy store must
        # refuse it (not hide it)
        self.clock.advance(seconds=1)
        self.conn().execute(
            "INSERT INTO leases(id, kind, scope, owner_id, granted_at, "
            "ends_at, state, released_at, release_owner_id, release_reason) "
            "VALUES('lease-reclaimed', 'session', 'sess-busy', 'agent', ?, "
            "'2030-01-01T00:00:00Z', 'reclaimed', ?, 'lead', 'gone')",
            (self.clock(), self.clock()))
        other = self.conn()
        other.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                meter.sweep()
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        finally:
            other.execute("ROLLBACK")
        self.assertEqual(len(self.leases.held_slots()), 1)

    def test_a_held_mutex_is_lock_held_and_writes_nothing(self):
        meter = self.meter(dict(CONFIG, lock_timeout_seconds=0.05))
        meter.record_reading(reading())
        fd = os.open(str(self.db) + ".cap-lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        os.write(fd, b"\0")
        os.lseek(fd, 0, 0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(fd, fcntl.LOCK_UN)
        self.addCleanup(release)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 30)
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertEqual(self.leases.held_slots(), [])

    def test_an_unusable_lock_path_refuses_the_request(self):
        meter = self.meter(dict(CONFIG, lock_timeout_seconds=0.05))
        meter.record_reading(reading())
        Path(str(self.db) + ".cap-lock").mkdir()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 30)
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertEqual(self.leases.held_slots(), [])

    def test_a_malformed_read_is_a_schema_refusal_and_the_next_read_works(self):
        import sqlite3
        meter = self.meter()
        meter.record_reading(reading())
        real = meter._conn

        class Malformed:
            failures = 1

            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, statement, *args):
                if statement.startswith("SELECT") and Malformed.failures:
                    Malformed.failures -= 1
                    raise sqlite3.DatabaseError("database disk image is "
                                                "malformed")
                return real.execute(statement, *args)

        meter._conn = Malformed()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.decide()
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertEqual(meter.decide().new_starts, 3)

    def test_a_read_only_store_refuses_and_the_next_write_works(self):
        meter = self.meter()
        meter.record_reading(reading())
        meter._conn.execute("PRAGMA query_only=1")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                meter.record_reading(reading(ram_bytes=2 * GB))
            self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        finally:
            meter._conn.execute("PRAGMA query_only=0")
        meter.record_reading(reading(ram_bytes=3 * GB))
        self.assertEqual(meter.decide().new_starts, 3)

    def test_a_failed_commit_rolls_back_and_the_next_write_works(self):
        meter = self.meter()
        real = meter._conn

        class CommitFails:
            failures = 1

            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, statement, *args):
                if statement == "COMMIT" and CommitFails.failures:
                    CommitFails.failures -= 1
                    raise __import__("sqlite3").OperationalError(
                        "database is locked")
                return real.execute(statement, *args)

        meter._conn = CommitFails()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.record_reading(reading())
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        meter.record_reading(reading(ram_bytes=2 * GB))
        self.assertEqual(real.execute(
            "SELECT COUNT(*) FROM cap_readings").fetchone()[0], 1)

    def test_an_unwritable_store_refuses(self):
        meter = self.meter()
        meter.record_reading(reading())
        real = meter._conn

        class ReadOnly:
            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, statement, *args):
                if statement.startswith(("BEGIN", "INSERT", "UPDATE")):
                    raise __import__("sqlite3").OperationalError(
                        "attempt to write a readonly database")
                return real.execute(statement, *args)

        meter._conn = ReadOnly()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.record_reading(reading())
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

class Slots(MeterCase):
    """GOV-6: the slot requests, and the slots a dead or unreadable tree holds."""

    def _cap(self, meter, slots):
        self.clock.advance(seconds=1)
        meter.record_reading(
            reading(ram_bytes=slots * GB,
                    free_bytes=quota.DISK_FLOOR
                    + max(slots, 1) * quota.WORKTREE_LEASE_BYTES))
        return meter.decide()

    def test_a_request_under_the_cap_is_granted(self):
        meter = self.meter()
        self._cap(meter, 2)
        first = meter.request_slot("lane-a", "sess-a", "agent", 600)
        second = meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertEqual(sorted(slot.session_id for slot in
                                self.leases.held_slots()),
                         sorted([first.session_id, second.session_id]))

    def test_a_slot_request_above_the_cap_is_refused(self):
        meter = self.meter()
        self._cap(meter, 1)
        held = meter.request_slot("lane-a", "sess-a", "agent", 600)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertEqual(caught.exception.code, ifc.CAP_EXCEEDED)
        self.assertEqual([slot.slot_id for slot in self.leases.held_slots()],
                         [held.slot_id])

    def test_two_requests_at_once_for_the_last_slot_get_one(self):
        """Two real processes ask for the last start at the same instant."""
        self._cap(self.meter(), 1)
        script = self.tmp / "ask.py"
        script.write_text(CHILD, encoding="utf-8")
        start = time.time() + 1.0
        children = [
            subprocess.Popen(
                [sys.executable, str(script), str(ROOT / "core"), str(self.db),
                 str(index), repr(start), json.dumps(CONFIG), self.clock()],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for index in range(2)]
        answers = []
        for child in children:
            out, err = child.communicate(timeout=60)
            self.assertEqual(child.returncode, 0, err)
            answers.append(json.loads(out.strip().splitlines()[-1]))
        self.assertEqual(sorted(answer["outcome"] for answer in answers),
                         ["granted", "refused"])
        self.assertEqual([answer["code"] for answer in answers
                          if answer["outcome"] == "refused"], [ifc.CAP_EXCEEDED])
        held = self.leases.held_slots()
        self.assertEqual(len(held), 1)
        granted = [answer for answer in answers
                   if answer["outcome"] == "granted"][0]
        self.assertEqual(held[0].slot_id, granted["slot"])

    def test_a_slot_taken_by_another_writer_backs_out(self):
        """The count is repeated after the insert: a lost race releases again."""
        meter = self.meter()
        self._cap(meter, 1)
        real = self.leases

        class Racing:
            def __getattr__(self, name):
                return getattr(real, name)

            def acquire_slot(self, lane, session, agent, ttl, lease_id=None,
                             note=None):
                real.acquire_slot("lane-b", "sess-other", "agent", 600)
                return real.acquire_slot(lane, session, agent, ttl, note=note)

        meter._leases = Racing()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 600)
        self.assertEqual(caught.exception.code, ifc.CAP_EXCEEDED)
        self.assertEqual([slot.session_id for slot in real.held_slots()],
                         ["sess-other"])

    def test_a_failed_back_out_is_retried_and_then_names_the_held_slot(self):
        meter = self.meter()
        self._cap(meter, 1)
        real = self.leases
        calls = {"acquire": 0, "release": 0}

        class Racing:
            def __getattr__(self, name):
                return getattr(real, name)

            def acquire_slot(self, lane, session, agent, ttl, lease_id=None,
                             note=None):
                calls["acquire"] += 1
                if calls["acquire"] == 1:
                    real.acquire_slot("lane-b", "sess-other", "agent", 600)
                return real.acquire_slot(lane, session, agent, ttl, note=note)

            def release_slot(self, slot_id, session_id):
                calls["release"] += 1
                if calls["release"] <= 3:
                    raise ifc.InterfaceRefused(
                        "LeaseStore", "release_slot", ifc.LOCK_HELD,
                        "the store is busy (injected)")
                return real.release_slot(slot_id, session_id)

        meter._leases = Racing()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 600)
        detail = caught.exception.detail or ""
        self.assertIn("still held", detail)
        self.assertIn("slot-", detail)
        self.assertEqual(len(real.held_slots()), 2)

    def _session(self, name, process, ttl=3600):
        return self.leases.acquire(
            "session", name, "agent",
            [ifc.ProcessIdentity(process.pid,
                                 ifc.process_creation_time(process.pid))], ttl)

    def test_a_dead_tree_frees_its_slot(self):
        grandchild_py = self.tmp / "grandchild.py"
        grandchild_py.write_text(
            "import time\ntime.sleep(300)\n", encoding="utf-8")
        child_py = self.tmp / "child.py"
        child_py.write_text(
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, sys.argv[1]])\n"
            "time.sleep(300)\n", encoding="utf-8")
        root_py = self.tmp / "root.py"
        root_py.write_text(
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, sys.argv[1], "
            "sys.argv[2]])\nprint(child.pid, flush=True)\ntime.sleep(300)\n",
            encoding="utf-8")
        root = subprocess.Popen([sys.executable, str(root_py), str(child_py),
                                 str(grandchild_py)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        self.processes.append(root)
        child_pid = int(root.stdout.readline().strip())
        meter = self.meter()
        self._cap(meter, 1)
        self._session("sess-tree", root)
        slot = meter.request_slot("lane-a", "sess-tree", "agent", 30)
        self.clock.advance(minutes=1)

        subprocess.run(["taskkill", "/PID", str(root.pid), "/T", "/F"],
                       capture_output=True)
        root.wait(timeout=15)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if ifc.process_creation_time(child_pid) is None:
                break
            time.sleep(0.05)

        tick = meter.tick()
        self.assertIn(slot.slot_id, tick.reclaimed)
        self.assertEqual(self.leases.held_slots(), [])

    def test_a_living_tree_keeps_its_slot(self):
        root = self.spawn("leaf", LEAF)
        meter = self.meter()
        self._cap(meter, 1)
        self._session("sess-live", root)
        slot = meter.request_slot("lane-a", "sess-live", "agent", 30)
        self.clock.advance(minutes=1)
        tick = meter.tick()
        self.assertNotIn(slot.slot_id, tick.reclaimed)
        self.assertEqual([row["reason"] for row in tick.held],
                         [ifc.LEASE_CHILD_ALIVE])
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [slot.slot_id])

    def test_an_unreadable_tree_keeps_its_slot(self):
        root = self.spawn("leaf", LEAF)
        meter = self.meter()
        self._cap(meter, 1)
        self.leases.acquire("session", "sess-blind", "agent",
                            [ifc.ProcessIdentity(root.pid, None)], 3600)
        slot = meter.request_slot("lane-a", "sess-blind", "agent", 30)
        self.clock.advance(minutes=1)
        tick = meter.tick()
        self.assertNotIn(slot.slot_id, tick.reclaimed)
        self.assertEqual([row["reason"] for row in tick.held],
                         [ifc.LEASE_CHILD_UNREADABLE])
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [slot.slot_id])

    def test_an_unreadable_slot_row_holds(self):
        meter = self.meter()
        self._cap(meter, 1)
        self.leases.acquire("session", "sess-corrupt", "agent", (), 3600)
        slot = meter.request_slot("lane-a", "sess-corrupt", "agent", 30)
        self.conn().execute(
            "UPDATE slot_leases SET ends_at='not-a-time' WHERE id=?",
            (slot.slot_id,))
        self.clock.advance(minutes=1)
        tick = meter.tick()
        self.assertNotIn(slot.slot_id, tick.reclaimed)
        self.assertEqual([row["reason"] for row in tick.held],
                         [ifc.LEASE_INVALID])
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [slot.slot_id])
        with self.assertRaises(ifc.InterfaceRefused):
            meter.request_slot("lane-a", "sess-other", "agent", 30)

    def test_a_reclaimed_session_releases_its_slot(self):
        root = self.spawn("leaf", LEAF)
        meter = self.meter()
        self._cap(meter, 1)
        lease = self._session("sess-dead", root, ttl=30)
        slot = meter.request_slot("lane-a", "sess-dead", "agent", 600)
        subprocess.run(["taskkill", "/PID", str(root.pid), "/T", "/F"],
                       capture_output=True)
        root.wait(timeout=15)
        self.clock.advance(minutes=1)
        self.leases.reclaim(lease.lease_id, live=())
        tick = meter.tick()
        self.assertEqual([row["slot_id"] for row in tick.released],
                         [slot.slot_id])
        self.assertEqual(tick.released[0]["reason"], "session_reclaimed")
        self.assertEqual(self.leases.held_slots(), [])

    def _plant_reclaimed(self, session, granted_at):
        self.conn().execute(
            "INSERT INTO leases(id, kind, scope, owner_id, granted_at, "
            "ends_at, state, released_at, release_owner_id, release_reason) "
            "VALUES(?, 'session', ?, 'agent', ?, '2030-01-01T00:00:00Z', "
            "'reclaimed', ?, 'lead', 'gone')",
            ("lease-reclaimed-" + session, session, granted_at, granted_at))

    def test_an_older_reclaimed_lease_proves_nothing(self):
        meter = self.meter()
        self._cap(meter, 1)
        slot = self.slot("sess-resumed")
        older = (self.clock.now - timedelta(hours=1)).strftime(
            cap_meter.TIME_FORMAT)
        self._plant_reclaimed("sess-resumed", older)
        tick = meter.tick()
        self.assertEqual(tick.released, ())
        self.assertEqual([row["slot_id"] for row in tick.unresolved],
                         [slot.slot_id])
        self.assertEqual(tick.unresolved[0]["reason"],
                         "reclaimed_lease_older_than_slot")
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [slot.slot_id])

    def test_a_reclaimed_lease_after_the_slot_releases_it(self):
        meter = self.meter()
        self._cap(meter, 1)
        slot = self.slot("sess-resumed")
        self.clock.advance(seconds=1)
        self._plant_reclaimed("sess-resumed", self.clock())
        tick = meter.tick()
        self.assertEqual([row["slot_id"] for row in tick.released],
                         [slot.slot_id])
        self.assertEqual(tick.released[0]["reason"], "session_reclaimed")
        self.assertEqual(self.leases.held_slots(), [])

    def test_a_released_lease_with_dead_processes_is_reclaimed(self):
        root = self.spawn("leaf", LEAF)
        meter = self.meter()
        self._cap(meter, 1)
        lease = self._session("sess-done", root, ttl=30)
        slot = meter.request_slot("lane-a", "sess-done", "agent", 30)
        subprocess.run(["taskkill", "/PID", str(root.pid), "/T", "/F"],
                       capture_output=True)
        root.wait(timeout=15)
        self.leases.release(lease.lease_id, "agent")
        self.clock.advance(minutes=1)
        tick = meter.tick()
        self.assertEqual(tick.reclaimed, (slot.slot_id,))
        self.assertEqual(tick.unresolved, ())
        self.assertEqual(self.leases.held_slots(), [])

    def test_an_invisible_grandchild_does_not_hold_the_slot(self):
        """The accepted limit: a grandchild whose root and parent both exited
        before the walk is invisible, and the slot IS freed (S7a must record
        children in the lease)."""
        body = (
            "import subprocess,sys,time\n"
            "n=int(sys.argv[1])\n"
            "if n:\n"
            " p=subprocess.Popen([sys.executable,'-B',__file__,str(n-1)],"
            "stdout=subprocess.PIPE,text=True)\n"
            " print(str(p.pid)+' '+p.stdout.readline().strip(),flush=True)\n"
            "else: print('',flush=True)\n"
            "time.sleep(300)\n")
        script = self.tmp / "orphan.py"
        script.write_text(body, encoding="utf-8")
        root = subprocess.Popen([sys.executable, "-B", str(script), "2"],
                                stdout=subprocess.PIPE, text=True)
        self.processes.append(root)
        pids = [int(one) for one in root.stdout.readline().split()]
        meter = self.meter()
        self._cap(meter, 1)
        self.leases.acquire(
            "session", "sess-orphan", "agent",
            [ifc.ProcessIdentity(root.pid,
                                 ifc.process_creation_time(root.pid))], 3600)
        slot = meter.request_slot("lane-a", "sess-orphan", "agent", 30)
        for pid in [root.pid] + pids[:-1]:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True)
        root.wait(timeout=15)
        # taskkill returns before the process is gone; a parent still in the
        # process table makes the grandchild visible and holds the slot
        until = time.monotonic() + 30
        while (any(ifc.process_creation_time(pid) for pid in pids[:-1])
               and time.monotonic() < until):
            time.sleep(0.05)
        self.clock.advance(minutes=1)
        tick = meter.tick()
        self.assertEqual(tick.reclaimed, (slot.slot_id,))
        subprocess.run(["taskkill", "/PID", str(pids[-1]), "/T", "/F"],
                       capture_output=True)

    def test_a_slot_with_no_session_lease_is_unresolved_and_can_be_released(self):
        meter = self.meter()
        self._cap(meter, 1)
        slot = meter.request_slot("lane-a", "sess-nobody", "agent", 600)
        tick = meter.tick()
        self.assertEqual([row["slot_id"] for row in tick.unresolved],
                         [slot.slot_id])
        self.assertEqual(tick.unresolved[0]["lane"], "lane-a")
        self.assertEqual(tick.unresolved[0]["session_id"], "sess-nobody")
        self.assertEqual(tick.unresolved[0]["reason"], "no_session_lease")
        self.assertIsNotNone(tick.unresolved[0]["age_seconds"])
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [slot.slot_id])
        self.leases.release_slot(slot.slot_id, "sess-nobody")
        self.assertEqual(self.leases.held_slots(), [])

    def test_a_ttl_is_required_and_positive(self):
        meter = self.meter()
        self._cap(meter, 1)
        for bad in (None, 0, -1, 0.5, 0.9, float("nan"), "30"):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    meter.request_slot("lane-a", "sess-a", "agent", bad)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
                self.assertIn("ttl_seconds", caught.exception.detail)
        self.assertEqual(self.leases.held_slots(), [])


class Contract(MeterCase):
    """The store the meter dispatches against is the real one, fully compliant."""

    def test_the_lease_store_passes_the_frozen_suite_in_implemented_mode(self):
        def factory():
            path = Path(tempfile.mkdtemp(prefix="cap-contract-"))
            self.addCleanup(force_remove, path)
            root = path / "harness"
            for folder in (root / "wt", root / "cache"):
                folder.mkdir(parents=True)
            environ = dict(os.environ, BVH_ROOT=str(root),
                           BVH_PATH_HARNESS_ROOT=str(root),
                           BVH_PATH_WT=str(root / "wt"),
                           BVH_PATH_CACHE=str(root / "cache"))
            store = lease_store.LeaseStore(path / "control.db", create=True,
                                           environ=environ)
            self.addCleanup(store.close)
            return store

        contract_suite.check_interface(self, "LeaseStore", factory(),
                                       expect="implemented", factory=factory)


if __name__ == "__main__":
    unittest.main()
