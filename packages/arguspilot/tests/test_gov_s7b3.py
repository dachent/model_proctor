#!/usr/bin/env python3
"""The twins of the S7b-3 smoke: the hour's backup, the WAL ceiling, the
external host and the tracker that outlives the process.

Each class holds one repair the smoke case needs; each is red on the base
without it. The smoke itself is `packages/arguspilot/tests/smoke/s7b3.py` and is
not discovered by this suite.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_s7b3.py" -v
"""
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _path in (_HERE, _HERE.parent, _HERE.parent / "gov", _HERE.parents[1] / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import fake_host  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_schema  # noqa: E402
import tick  # noqa: E402

HOUR = 3600


def _ledger(root):
    import ledger
    return ledger.Ledger.open(root.db)


def _at(minutes):
    """A fixed clock: 2026-12-25T10:00:00Z plus `minutes`."""
    from datetime import datetime, timedelta, timezone
    moment = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc) + \
        timedelta(minutes=minutes)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Backup(GovCase):
    """F2: the tick takes a backup at the interval the plan names (hourly)."""

    def test_the_first_tick_takes_one_and_the_hour_holds_the_next(self):
        # no interval in the config: the plan's hour is the default
        governor = self.governor()
        governor._clock.set(_at(0))
        first = governor.run_tick()
        self.assertEqual(first.backup["state"], "taken", first.backup)
        self.assertEqual(first.backup["interval_seconds"], 3600)
        path = Path(first.backup["path"])
        self.assertTrue(path.is_file())
        self.assertTrue(Path(str(path) + ".record.json").is_file(),
                        "the record beside the backup")
        self.assertGreater(first.backup["bytes"], 0)
        self.assertGreater(first.backup["events"], 0)
        rows = self.conn.execute("SELECT id, path FROM backups").fetchall()
        self.assertEqual(len(rows), 1)
        events = gov_kit.events(self.conn, entity_type="backup")
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]["payload"])["path"], str(path))

        governor._clock.set(_at(1))
        second = governor.run_tick()
        self.assertEqual(second.backup["state"], "not_due", second.backup)
        self.assertEqual(len(self.conn.execute(
            "SELECT id FROM backups").fetchall()), 1)

        governor._clock.set(_at(60))
        third = governor.run_tick()
        self.assertEqual(third.backup["state"], "taken", third.backup)
        self.assertEqual(len(self.conn.execute(
            "SELECT id FROM backups").fetchall()), 2)
        self.assertNotEqual(third.backup["path"], first.backup["path"])

    def test_a_folder_that_cannot_be_written_is_named_and_the_tick_goes_on(self):
        blocker = self.roots.tmp / "not-a-folder"
        blocker.write_text("a file, not a folder", encoding="utf-8")
        governor = self.governor(backup_interval_seconds=HOUR,
                                 backups=str(blocker / "backups"))
        governor._clock.set(_at(0))
        report = governor.run_tick()
        self.assertEqual(report.backup["state"], "refused", report.backup)
        self.assertTrue(report.backup.get("code"), report.backup)
        # the tick is not the backup's: it still records itself and publishes
        self.assertEqual(report.dispatch["state"], "ok", report.dispatch)
        self.assertGreater(len(gov_kit.events(self.conn, entity_type="tick")), 0)

    def test_an_interval_that_is_not_a_positive_number_refuses_the_start(self):
        for bad in (0, -5, "3600", 1.5):
            with self.assertRaises(tick.GovRefused) as caught:
                self.governor(backup_interval_seconds=bad)
            self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID, bad)


class Wal(GovCase):
    """F3: the tick bounds the WAL against a ceiling fixed in the config."""

    def _hold(self):
        """A second process's reader: a read transaction open on the store."""
        conn = sqlite3.connect(str(self.roots.db))
        conn.isolation_level = None
        conn.execute("BEGIN")
        conn.execute("SELECT COUNT(*) FROM events").fetchone()
        self.addCleanup(conn.close)
        return conn

    def _wal(self):
        path = Path(str(self.roots.db) + "-wal")
        return path.stat().st_size if path.exists() else 0

    def test_a_ceiling_above_the_writes_is_met_and_nothing_is_paged(self):
        governor = self.governor(wal_ceiling_bytes=64 * 1024 ** 2)
        report = governor.run_tick()
        self.assertEqual(report.wal["state"], "under", report.wal)
        self.assertEqual(report.wal["ceiling"], 64 * 1024 ** 2)
        self.assertEqual([one for one in report.pages
                          if one.get("code") == "wal_over_ceiling"], [])

    def test_a_held_reader_is_paged_once_and_the_condition_closes(self):
        # the ceiling is fixed after a few ticks and just below the log they
        # left: over by a little, and still above one tick's own write (the
        # check runs before a tick's writes, and a cut inside a tick leaves the
        # tick's own pages in the log)
        governor = self.governor(wal_ceiling_bytes=64 * 1024 ** 2)
        for _ in range(4):
            governor.run_tick()
        ceiling = self._wal() - 4096
        governor.wal_ceiling = ceiling
        self.assertGreater(self._wal(), ceiling)
        reader = self._hold()
        report = governor.run_tick()
        self.assertEqual(report.wal["state"], "held", report.wal)
        page = [one for one in report.pages
                if one.get("code") == "wal_over_ceiling"]
        self.assertEqual(len(page), 1, report.pages)
        self.assertEqual(page[0]["state"], "delivered", page[0])
        tracker = self.tracker(governor)
        comments = tracker.comments.get(governor.config["page_ticket"], [])
        self.assertEqual(len(comments), 1)
        # a second tick over the ceiling is the same condition: no second page
        again = governor.run_tick()
        self.assertEqual(again.wal["state"], "held", again.wal)
        self.assertEqual(len(tracker.comments.get(
            governor.config["page_ticket"], [])), 1)
        # the reader ends; the next tick cuts the WAL and the condition closes
        reader.execute("ROLLBACK")
        after = governor.run_tick()
        self.assertEqual(after.wal["state"], "under", after.wal)
        self.assertLessEqual(self._wal(), ceiling)
        closed = [one for one in after.conditions
                  if one.get("state") == "closed"]
        self.assertTrue(closed, after.conditions)


class Host(GovCase):
    """F1a: the config names a host that is another process, or nothing."""

    def _external(self):
        """A fake host in this test that the governor reaches over loopback."""
        host = fake_host.FakeHost(server_id="srv-ext", host_version="2.10.2",
                                  token="tok-external-0123456789")
        host.start()
        self.addCleanup(host.stop)
        folder = self.roots.tmp / "host"
        folder.mkdir(parents=True, exist_ok=True)
        import time as _time
        now_ms = int(_time.time() * 1000)
        (folder / "srv-ext.json").write_text(json.dumps({
            "server_id": "srv-ext", "host": "127.0.0.1", "port": host.port,
            "pid": os.getpid(), "host_version": "2.11.0",
            "product": "kimi-code-desktop", "started_at": now_ms,
            "heartbeat_at": now_ms}), encoding="utf-8")
        (folder / "server.token").write_text("tok-external-0123456789",
                                             encoding="utf-8")
        return host, folder

    def test_the_governor_reaches_the_named_host_and_starts_no_host_of_its_own(self):
        host, folder = self._external()
        governor = self.governor(fake_host=str(folder))
        report = governor.run_tick()
        self.assertIsNone(governor.host.fake,
                          "a named host means no host in this process")
        self.assertEqual(len(report.dispatch["started"]), 1, report.dispatch)
        self.assertEqual(host.creates, 1)
        self.assertEqual(list(host.sessions.values())[0]["title"],
                         ">> s7a/lane-a")
        self.assertEqual(host.invalid_answers, [])

    def test_a_named_folder_with_no_live_record_starts_nothing(self):
        folder = self.roots.tmp / "host"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "server.token").write_text("tok-external-0123456789",
                                             encoding="utf-8")
        governor = self.governor(fake_host=str(folder))
        report = governor.run_tick()
        self.assertIsNone(governor.host.fake)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        # the lane cannot be read, so nothing starts and the tick says why
        named = [one for one in report.dispatch["no_start"]
                 if one.get("state") == "unknown"]
        self.assertTrue(named, report.dispatch)
        self.assertIn("no record", named[0]["detail"])


class Bounded(GovCase):
    """Q1: a shipped read closes its transaction within its bound."""

    def _free_log(self):
        """Can the log be cut at once? Then nothing holds it."""
        conn = sqlite3.connect(str(self.roots.db))
        conn.isolation_level = None
        try:
            busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            conn.close()
        path = Path(str(self.roots.db) + "-wal")
        return int(busy), path.stat().st_size if path.exists() else 0

    def test_a_reading_inside_its_bound_returns_and_holds_nothing(self):
        import wal
        self.assertEqual(wal.read_bound_of({}), wal.DEFAULT_READ_BOUND_SECONDS)
        self.assertEqual(wal.read_bound_of({"wal_read_bound_seconds": 2}), 2)
        with self.assertRaises(wal.WalRefused):
            wal.read_bound_of({"wal_read_bound_seconds": 0})
        governor = self.governor(wal_ceiling_bytes=64 * 1024 ** 2,
                                 wal_read_bound_seconds=2)
        governor.run_tick()
        self.assertEqual(governor.run_tick().wal["read_bound_seconds"], 2)
        store = _ledger(self.roots)
        try:
            with wal.reader(store, "the twin", 5) as read:
                rows = read(lambda conn: conn.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0])
            self.assertGreater(rows, 0)
        finally:
            store.close()
        busy, size = self._free_log()
        self.assertEqual(busy, 0, "the log is still pinned")
        self.assertEqual(size, 0, "the log is still pinned")

    def test_a_reading_past_its_bound_is_void_and_holds_nothing(self):
        import wal
        governor = self.governor(wal_ceiling_bytes=64 * 1024 ** 2)
        governor.run_tick()
        store = _ledger(self.roots)
        try:
            with self.assertRaises(wal.ReadingVoid) as caught:
                with wal.reader(store, "a slow consumer", 0.1) as read:
                    read(lambda conn: time.sleep(0.4))
        finally:
            store.close()
        # S3-O20: the void names its bound and the seconds it spent, so a status
        # that was cut says so instead of carrying SQLite's bare "interrupted"
        void = caught.exception
        self.assertEqual(void.bound, 0.1)
        # one clock step is allowed: Windows' monotonic clock ticks in
        # steps of 15.6 ms, so 0.4 s may read as 0.39 s
        self.assertGreaterEqual(void.spent, 0.4 - 0.0156)
        self.assertIn("bound of 0.1s", str(void))
        self.assertIn("after %.1fs" % void.spent, str(void))
        busy, size = self._free_log()
        self.assertEqual(busy, 0, "a void reading still held the log")
        self.assertEqual(size, 0, "a void reading still held the log")

    def test_a_bound_that_is_not_finite_is_refused(self):
        """M3 (neon finding 10c): inf would switch the bound off; it is refused."""
        import wal
        store = _ledger(self.roots)
        try:
            for bound in (float("inf"), float("nan")):
                with self.assertRaises(wal.WalRefused, msg=repr(bound)):
                    with wal.reader(store, "a bound", bound) as read:
                        read(lambda conn: conn.execute(
                            "SELECT COUNT(*) FROM events").fetchone())
        finally:
            store.close()

    def test_a_shipped_read_of_the_store_closes_it(self):
        """The seam every shipped reader uses: open, read, close; the log is free."""
        import ledger
        governor = self.governor(wal_ceiling_bytes=64 * 1024 ** 2)
        governor.run_tick()
        for opener in (lambda: state_schema.open_control(self.roots.db,
                                                        create=False),
                       lambda: ledger.Ledger.open(self.roots.db)):
            handle = opener()
            try:
                conn = getattr(handle, "connection", lambda: handle)()
                rows = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                self.assertGreater(rows, 0)
            finally:
                handle.close()
            busy, size = self._free_log()
            self.assertEqual((busy, size), (0, 0),
                             "%r left the log held" % (opener,))

class Reading(GovCase):
    """F4: the in-flight count is read through the host, so the cap can fall."""

    def test_the_in_flight_count_comes_from_the_host(self):
        governor = self.governor()
        governor.run_tick()                  # one lane starts; its turn opens
        row = tick.reading_now(self.roots.state, governor.leases(),
                               governor.host, governor.page_policy)
        self.assertEqual(row["provider_in_flight"], 1, row)
        self.assertIn("1 busy of 1 slots", row["provider_source"])
        for sid in list(governor.host.fake.sessions):
            governor.host.fake.finish(sid)
        idle = tick.reading_now(self.roots.state, governor.leases(),
                                governor.host, governor.page_policy)
        self.assertEqual(idle["provider_in_flight"], 0, idle)

        class Unreadable:
            def session(self, sid):
                raise OSError("the host did not answer")

        blind = tick.reading_now(self.roots.state, governor.leases(),
                                 Unreadable(), governor.page_policy)
        self.assertEqual(blind["provider_in_flight"], 1, blind)
        self.assertIn("unreadable", blind["provider_source"])


class Tracker(GovCase):
    """F1b: the tracker's state is one file, so a second process sees it."""

    def _build(self, state):
        import adapters
        return adapters.build("fake", config={"fake_tracker": str(state)})

    def test_two_processes_share_one_remote(self):
        state = self.roots.tmp / "remote.json"
        first = self._build(state)
        self.addCleanup(lambda: first.session_host.fake.stop())
        delivery = first.tracker.comment("PROJ-1", "a page", "key-1")
        self.assertTrue(delivery.remote_id)

        second = self._build(state)
        self.addCleanup(lambda: second.session_host.fake.stop())
        found = second.tracker.lookup_by_key("key-1")
        self.assertEqual(found.remote_id, delivery.remote_id)
        self.assertEqual(len(second.tracker.read_comments("PROJ-1")), 1)
        # the same intent key again is the same object, never a second one
        again = second.tracker.comment("PROJ-1", "a page", "key-1")
        self.assertEqual(again.remote_id, delivery.remote_id)
        self.assertEqual(len(second.tracker.read_comments("PROJ-1")), 1)
        # and the first process reads the second's write
        third = second.tracker.comment("PROJ-1", "another page", "key-2")
        self.assertEqual(len(first.tracker.read_comments("PROJ-1")), 2)
        self.assertEqual(first.tracker.lookup_by_key("key-2").remote_id,
                         third.remote_id)
        # the tickets and the settings are the strict tracker's own
        self.assertEqual(first.tracker.read_ticket("PROJ-1").state,
                         "In Progress")
        self.assertEqual([one.name for one in first.tracker.read_settings()],
                         [one.name for one in second.tracker.read_settings()])


if __name__ == "__main__":
    unittest.main()
