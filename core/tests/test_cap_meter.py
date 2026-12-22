#!/usr/bin/env python3
"""core/cap_meter.py: the dynamic cap (GOV-6, S2 leg) and its slot requests.

The plan's GOV-6 terms computed from injected readings, the decision row each
tick stores, and the request path that refuses a slot above the cap. The slot
rows themselves are `core/lease_store.py`'s: this test takes and frees every
slot through that store's public calls and never writes `slot_leases` itself,
except to plant the one corrupt row the plan's "unreadable = held" rule is
about.

Every store is a `control.db` under a temporary directory; nothing touches a
real governor root, this machine's running loop or the network. Process
identities are real Windows processes this test spawns and kills (4.3a item 6),
so a dead tree is dead for the same reason it will be dead in production.

Run: python -m unittest core.tests.test_cap_meter -v
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
import json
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

CHILD = '''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import cap_meter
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
    except cap_meter.CapRefused as exc:
        print(json.dumps({"outcome": "refused", "code": exc.code}))
finally:
    meter.close()
    leases.close()
'''

LEAF = "import time\ntime.sleep(300)\n"

CONFIG = {
    "lane_peak_bytes": 1 * GB,
    "provider_max_in_flight": 100,
    "provider_max_input_tokens": 10 ** 9,
    "tokens_per_lane": 1,
    "max_reading_age_seconds": 60,
}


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
    """A complete reading whose terms are known: cap 3 unless a value moves."""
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

    def meter(self, config=None, clock=None, **kwargs):
        meter = cap_meter.CapMeter(self.db, self.leases,
                                   CONFIG if config is None else config,
                                   clock=clock or self.clock, **kwargs)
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


class Readings(MeterCase):
    """GOV-6: the cap follows the readings and never a missing or stale one."""

    def test_injected_readings_change_the_cap_in_one_tick(self):
        meter = self.meter()
        first = meter.record_reading(reading(ram_bytes=1 * GB))
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 1)
        self.assertFalse(tick.decision.paused)
        self.assertEqual(tick.decision.reading_id, first)

        second = meter.record_reading(reading(ram_bytes=2 * GB))
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 2)
        self.assertEqual(tick.decision.reading_id, second)

        third = meter.record_reading(
            reading(ram_bytes=4 * GB,
                    wt_bytes=quota.CLASS_CAPS["wt"]
                    - 1 * quota.WORKTREE_LEASE_BYTES))
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 1)

        rows = self._decisions()
        self.assertEqual([row["cap"] for row in rows], [1, 2, 1])
        self.assertEqual(rows[-1]["reading_id"], third)
        self.assertEqual(rows[-1]["paused"], 0)

    def _decisions(self):
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        return conn.execute("SELECT * FROM cap_decisions ORDER BY rowid"
                            ).fetchall()

    def test_a_missing_reading_never_raises_the_cap(self):
        meter = self.meter()
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_missing")
        with self.assertRaises(cap_meter.CapRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 30)
        self.assertEqual(caught.exception.code, "cap_exceeded")

    def test_a_reading_written_during_the_decision_is_reobserved(self):
        """The reading is re-read inside the write's transaction, not before it.

        The meter's observer is made to answer with the **older** reading once,
        which is exactly what a writer landing between the observation and the
        insert leaves behind; the decision must name the newer reading, not the
        one the observer handed it.
        """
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

    def test_a_stale_reading_never_raises_the_cap(self):
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=3 * GB))
        self.assertEqual(meter.decide().cap, 3)
        self.clock.advance(seconds=121)
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_stale")

    def test_an_unreadable_reading_pauses(self):
        meter = self.meter()
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute(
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
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        flag = conn.execute("SELECT incomplete FROM cap_readings WHERE id=?",
                            (stored,)).fetchone()[0]
        self.assertEqual(flag, 1)
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "reading_incomplete")

    def test_the_disk_floor_pauses_in_one_tick(self):
        meter = self.meter()
        meter.record_reading(reading(free_bytes=quota.DISK_FLOOR,
                                     ram_bytes=9 * GB))
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self.assertTrue(tick.decision.paused)
        self._assert_reason(tick.decision, "disk_floor")

    def test_an_exhausted_provider_credit_is_zero_slots(self):
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=9 * GB, provider_credit="0"))
        tick = meter.tick()
        self.assertEqual(tick.decision.cap, 0)
        self._assert_reason(tick.decision, "provider_exhausted")

    def test_an_unreported_credit_holds_nothing(self):
        meter = self.meter()
        meter.record_reading(reading(ram_bytes=2 * GB, provider_credit=None))
        self.assertEqual(meter.decide().cap, 2)

    def test_the_provider_terms_limit_the_cap(self):
        config = dict(CONFIG, provider_max_in_flight=2,
                      provider_max_input_tokens=10, tokens_per_lane=4)
        meter = self.meter(config=config)
        meter.record_reading(reading(ram_bytes=9 * GB,
                                     provider_in_flight=1,
                                     provider_input_tokens=0))
        self.assertEqual(meter.decide().cap, 1)
        meter.record_reading(reading(ram_bytes=9 * GB, provider_in_flight=0,
                                     provider_input_tokens=6))
        self.assertEqual(meter.decide().cap, 1)

    def test_a_bad_reading_is_refused_before_it_is_stored(self):
        meter = self.meter()
        for bad in ({"ram_bytes": -1}, {"ram_bytes": True},
                    {"ram_bytes": "12"}, {"free_bytes": 1.5},
                    {"nonsense": 1}, {"provider_credit": "unknown"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    meter.record_reading(reading(**bad))
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM cap_readings").fetchone()[0], 0)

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
                    {"busy_timeout_ms": 0}, {"lane_peak_byte": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused):
                    cap_meter.CapMeter(self.db, self.leases,
                                       dict(CONFIG, **bad), clock=self.clock)

    def test_a_meter_on_another_store_refuses(self):
        other = lease_store.LeaseStore(self.tmp / "other.db", create=True,
                                       clock=self.clock)
        self.addCleanup(other.close)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            cap_meter.CapMeter(self.db, other, CONFIG, clock=self.clock)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def _assert_reason(self, decision, name):
        reasons = [reason.get("reason") for reason in decision.reasons]
        self.assertIn(name, reasons, decision.reasons)


class Store(MeterCase):
    """A store that exists but is unusable refuses; it is never read as empty."""

    def test_a_closed_store_refuses(self):
        meter = self.meter()
        meter.close()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.tick()
        self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_busy_store_is_lock_held(self):
        meter = self.meter(config=dict(CONFIG, busy_timeout_ms=100))
        other = state_schema.open_control(self.db)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                meter.record_reading(reading())
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        finally:
            other.execute("ROLLBACK")

    def test_a_held_mutex_is_lock_held_and_writes_nothing(self):
        meter = self.meter(config=dict(CONFIG, lock_timeout_seconds=0.05))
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
        """A lock that cannot be taken is a refusal, never an unlocked write."""
        meter = self.meter()
        meter.record_reading(reading())
        Path(str(self.db) + ".cap-lock").mkdir()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 30)
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertEqual(self.leases.held_slots(), [])


class Slots(MeterCase):
    """GOV-6: the slot requests, and the slots a dead or unreadable tree holds."""

    def _cap(self, meter, slots):
        meter.record_reading(
            reading(ram_bytes=slots * GB,
                    free_bytes=quota.DISK_FLOOR
                    + max(slots, 1) * quota.WORKTREE_LEASE_BYTES))
        return meter.tick().decision

    def test_a_request_under_the_cap_is_granted(self):
        meter = self.meter()
        self._cap(meter, 2)
        first = meter.request_slot("lane-a", "sess-a", "agent", 600)
        second = meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertEqual(sorted(slot.session_id for slot in
                                self.leases.held_slots()),
                         sorted([first.session_id, second.session_id]))
        self.assertEqual(sorted(slot.slot_id for slot in meter.slots()),
                         sorted([first.slot_id, second.slot_id]))

    def test_a_slot_counted_before_another_writer_backs_out(self):
        """The count is repeated after the insert: a lost race releases again.

        The proxy hands the meter a **stale count** — the state before a real
        competitor took a slot directly from the store — which is exactly the
        interleaving the mutex prevents between two meters and the recount
        catches otherwise. Every row here is a real slot row in the store.
        """
        meter = self.meter()
        self._cap(meter, 1)
        real = self.leases
        competitor = {}

        class StaleCount:
            def __getattr__(self, name):
                return getattr(real, name)

            def held_slots(self, lane=None):
                if not competitor:
                    competitor["slot"] = real.acquire_slot(
                        "lane-a", "sess-other", "agent", 600)
                    return []
                return real.held_slots(lane)

        meter._leases = StaleCount()
        with self.assertRaises(cap_meter.CapRefused) as caught:
            meter.request_slot("lane-a", "sess-a", "agent", 600)
        self.assertEqual(caught.exception.code, "cap_exceeded")
        held = real.held_slots()
        self.assertEqual([slot.session_id for slot in held], ["sess-other"])

    def test_a_slot_request_above_the_cap_is_refused(self):
        meter = self.meter()
        decision = self._cap(meter, 1)
        self.assertEqual(decision.cap, 1)
        held = meter.request_slot("lane-a", "sess-a", "agent", 600)
        with self.assertRaises(cap_meter.CapRefused) as caught:
            meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertEqual(caught.exception.code, "cap_exceeded")
        self.assertEqual([slot.slot_id for slot in self.leases.held_slots()],
                         [held.slot_id])

    def test_two_requests_at_once_for_the_last_slot_get_one(self):
        """Two real processes ask for the last slot at the same instant."""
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
        refused = [answer for answer in answers
                   if answer["outcome"] == "refused"][0]
        self.assertEqual(refused["code"], "cap_exceeded")
        held = self.leases.held_slots()
        self.assertEqual(len(held), 1)
        granted = [answer for answer in answers
                   if answer["outcome"] == "granted"][0]
        self.assertEqual(held[0].slot_id, granted["slot"])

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

        report = meter.tick()
        self.assertIn(slot.slot_id, report.reclaimed)
        self.assertEqual(self.leases.held_slots(), [])
        self.assertEqual(meter.decide().cap, 1)

    def test_a_living_tree_keeps_its_slot(self):
        root = self.spawn("leaf", LEAF)
        meter = self.meter()
        self._cap(meter, 1)
        self._session("sess-live", root)
        slot = meter.request_slot("lane-a", "sess-live", "agent", 30)
        self.clock.advance(minutes=1)
        report = meter.tick()
        self.assertNotIn(slot.slot_id, report.reclaimed)
        self.assertEqual([row["reason"] for row in report.held],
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
        report = meter.tick()
        self.assertNotIn(slot.slot_id, report.reclaimed)
        self.assertEqual([row["reason"] for row in report.held],
                         [ifc.LEASE_CHILD_UNREADABLE])
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [slot.slot_id])

    def test_an_unreadable_slot_row_holds(self):
        root = self.spawn("leaf", LEAF)
        meter = self.meter()
        self._cap(meter, 1)
        self._session("sess-corrupt", root)
        slot = meter.request_slot("lane-a", "sess-corrupt", "agent", 30)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE slot_leases SET ends_at='not-a-time' WHERE id=?",
                     (slot.slot_id,))
        self.clock.advance(minutes=1)
        report = meter.tick()
        self.assertNotIn(slot.slot_id, report.reclaimed)
        self.assertEqual([row["reason"] for row in report.held],
                         [ifc.LEASE_INVALID])
        self.assertEqual([one.slot_id for one in self.leases.held_slots()],
                         [slot.slot_id])
        with self.assertRaises(cap_meter.CapRefused):
            meter.request_slot("lane-a", "sess-other", "agent", 30)

    def test_a_slot_with_no_end_time_is_never_reclaimed(self):
        meter = self.meter()
        self._cap(meter, 1)
        slot = meter.request_slot("lane-a", "sess-a", "agent", 0)
        self.clock.advance(hours=1)
        report = meter.tick()
        self.assertNotIn(slot.slot_id, report.reclaimed)
        self.assertEqual([row["reason"] for row in report.held],
                         [ifc.LEASE_NOT_EXPIRED])

    def test_a_released_slot_frees_capacity_for_the_next_request(self):
        meter = self.meter()
        self._cap(meter, 1)
        first = meter.request_slot("lane-a", "sess-a", "agent", 600)
        with self.assertRaises(cap_meter.CapRefused):
            meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.leases.release_slot(first.slot_id, "sess-a")
        second = meter.request_slot("lane-a", "sess-b", "agent", 600)
        self.assertEqual(second.session_id, "sess-b")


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
