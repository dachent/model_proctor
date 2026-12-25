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
import tick  # noqa: E402

HOUR = 3600


def _at(minutes):
    """A fixed clock: 2026-12-25T10:00:00Z plus `minutes`."""
    from datetime import datetime, timedelta, timezone
    moment = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc) + \
        timedelta(minutes=minutes)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Backup(GovCase):
    """F2: the tick takes a backup at the interval the plan names (hourly)."""

    def test_the_first_tick_takes_one_and_the_hour_holds_the_next(self):
        governor = self.governor(backup_interval_seconds=HOUR)
        governor._clock.set(_at(0))
        first = governor.run_tick()
        self.assertEqual(first.backup["state"], "taken", first.backup)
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

    def test_the_plans_hour_is_the_default_when_the_config_names_none(self):
        governor = self.governor()
        governor._clock.set(_at(0))
        first = governor.run_tick()
        self.assertEqual(first.backup["state"], "taken", first.backup)
        self.assertEqual(first.backup["interval_seconds"], 3600)
        governor._clock.set(_at(59))
        self.assertEqual(governor.run_tick().backup["state"], "not_due")
        governor._clock.set(_at(60))
        self.assertEqual(governor.run_tick().backup["state"], "taken")

    def test_an_interval_that_is_not_a_positive_number_refuses_the_start(self):
        with self.assertRaises(tick.GovRefused) as caught:
            self.governor(backup_interval_seconds=0)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)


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
        folder = self.roots.tmp / "instances"
        folder.mkdir(parents=True, exist_ok=True)
        import time as _time
        now_ms = int(_time.time() * 1000)
        (folder / "srv-ext.json").write_text(json.dumps({
            "server_id": "srv-ext", "host": "127.0.0.1", "port": host.port,
            "pid": os.getpid(), "host_version": "2.10.2",
            "product": "kimi-code-desktop", "started_at": now_ms,
            "heartbeat_at": now_ms}), encoding="utf-8")
        token = self.roots.tmp / "host.token"
        token.write_text("tok-external-0123456789", encoding="utf-8")
        return host, folder, token

    def test_the_governor_reaches_the_named_host_and_starts_no_host_of_its_own(self):
        host, folder, token = self._external()
        governor = self.governor(host_instances=str(folder),
                                 host_token=str(token))
        report = governor.run_tick()
        self.assertIsNone(governor.host.fake,
                          "a named host means no host in this process")
        self.assertEqual(len(report.dispatch["started"]), 1, report.dispatch)
        self.assertEqual(host.creates, 1)
        self.assertEqual(list(host.sessions.values())[0]["title"],
                         ">> s7a/lane-a")
        self.assertEqual(host.invalid_answers, [])

    def test_a_named_folder_with_no_live_record_starts_nothing(self):
        folder = self.roots.tmp / "instances"
        folder.mkdir(parents=True, exist_ok=True)
        token = self.roots.tmp / "host.token"
        token.write_text("tok-external-0123456789", encoding="utf-8")
        governor = self.governor(host_instances=str(folder),
                                 host_token=str(token))
        report = governor.run_tick()
        self.assertIsNone(governor.host.fake)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        # the lane cannot be read, so nothing starts and the tick says why
        named = [one for one in report.dispatch["no_start"]
                 if one.get("state") == "unknown"]
        self.assertTrue(named, report.dispatch)
        self.assertIn("no record", named[0]["detail"])


class Reading(GovCase):
    """F4: the in-flight count is read through the host, so the cap can fall."""

    def test_a_running_lane_is_one_request_in_flight(self):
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

    def test_an_unreadable_session_counts_as_busy(self):
        governor = self.governor()
        governor.run_tick()
        class Unreadable:
            def session(self, sid):
                raise OSError("the host did not answer")
        row = tick.reading_now(self.roots.state, governor.leases(),
                               Unreadable(), governor.page_policy)
        self.assertEqual(row["provider_in_flight"], 1, row)
        self.assertIn("1 unreadable", row["provider_source"])


class Tracker(GovCase):
    """F1b: the tracker's state is one file, so a second process sees it."""

    def _build(self, state):
        import adapters
        return adapters.build("fake", config={"fake_state": str(state)})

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
