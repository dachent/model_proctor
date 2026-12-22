#!/usr/bin/env python3
"""test_backup — P02 acceptance item `led-1-failed-schema-change-old-release`.

Two rules, both from LED-1:

  * R24: a schema change runs on a copy; the old file and the old release stay
    until the new one completes a tick, and come back if it does not. The test
    fails the migration, then shows the original byte-identical, still readable,
    with no half copy left behind;
  * the hourly backup is the SQLite backup API, not a file copy (3.4). The test
    makes the difference visible: with `wal_autocheckpoint=0` and a non-empty
    `-wal`, copying the main file alone loses the committed rows.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import backup  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema as schema  # noqa: E402

NOW = "2026-12-21T00:00:00"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-backup-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"

    def store(self, path=None, events=3, autocheckpoint=None):
        store = ledger.Ledger.create(path or self.db, at=NOW)
        self.addCleanup(store.close)
        conn = store.connection()
        if autocheckpoint is not None:
            conn.execute("PRAGMA wal_autocheckpoint=%d" % autocheckpoint)
        for number in range(1, events + 1):
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW), number - 1)
        return store


class Backup(Base):
    @staticmethod
    def events_in(path):
        try:
            handle = sqlite3.connect(str(path))
        except sqlite3.DatabaseError:
            return None
        try:
            return handle.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        except sqlite3.DatabaseError:
            return 0
        finally:
            handle.close()

    def test_the_backup_api_copies_what_a_file_copy_loses(self):
        store = self.store(autocheckpoint=0)
        conn = store.connection()
        wal = Path(str(self.db) + "-wal")
        self.assertTrue(wal.exists() and wal.stat().st_size > 0,
                        "nothing is in the WAL, so the case would prove nothing")
        before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        self.assertEqual(record.integrity_ok, 1)
        self.assertEqual(self.events_in(record.path), before,
                         "the backup carries the store as it was taken")
        self.assertEqual(record.sha256, sha256(record.path))
        # the file copy of the main file alone
        copy = self.tmp / "copy.db"
        shutil.copy2(self.db, copy)
        self.assertLess(self.events_in(copy), before,
                        "the main file held everything after all: the WAL check "
                        "did not make this case discriminate")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                         before + 1, "the backup records itself in the store")

    def test_a_backup_opens_verifies_and_restores(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        copy = ledger.Ledger.open(record.path)
        self.addCleanup(copy.close)
        self.assertEqual([event.event_id for event in copy.events("ticket",
                                                                  "PROJ-1")],
                         ["EV-1", "EV-2", "EV-3"])
        self.assertTrue(copy.verify_chain(copy.connection()))
        target = self.tmp / "restored" / "control.db"
        drill = backup.restore(record.path, target, at=NOW)
        self.assertEqual(drill.outcome, "passed")
        restored = ledger.Ledger.open(target)
        self.addCleanup(restored.close)
        self.assertEqual([event.event_id for event in
                          restored.events("ticket", "PROJ-1")],
                         ["EV-1", "EV-2", "EV-3"])
        self.assertEqual(restored.recompute_chain(restored.connection(), 3),
                         store.recompute_chain(store.connection(), 3),
                         "the restored rows are the rows the backup took")
        self.assertTrue(restored.verify_chain(restored.connection()))
        # a restore does not overwrite a live store without being told to
        with self.assertRaises(ifc.InterfaceRefused):
            backup.restore(record.path, target, at=NOW)
        # the rows are in the store the backup came from
        rows = store.connection().execute(
            "SELECT integrity_ok, bytes FROM backups").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], 1)
        self.assertEqual(rows[0][1], Path(record.path).stat().st_size)

    def test_a_missing_backup_refuses(self):
        store = self.store()
        with self.assertRaises(schema.SchemaRefused):
            backup.restore(self.tmp / "backups" / "nope.db",
                           self.tmp / "restored" / "control.db", at=NOW)
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM restore_drills").fetchone()[0], 0)


class SchemaChange(Base):
    BROKEN = tuple(schema.CONTROL_MIGRATIONS) + (
        schema.Migration(2, "broken", ("CREATE TABLE events (x)",)),)
    GOOD = tuple(schema.CONTROL_MIGRATIONS) + (
        schema.Migration(2, "add a table",
                         ("CREATE TABLE moved (a TEXT)",)),)

    def test_the_old_file_stays_after_a_failed_migration(self):
        store = self.store()
        # the backup and its record are the last write the old release sees, so
        # the byte comparison is about the change and not about the settle
        prepared = backup.prepare(self.db, at=NOW,
                                  backups_dir=self.tmp / "backups")
        before = sha256(self.db)
        record = backup.change_schema(self.db, self.BROKEN, at=NOW,
                                      prepared=prepared)
        self.assertFalse(record.ok)
        self.assertIn("migration_failed", record.error)
        self.assertEqual(sha256(self.db), before,
                         "a failed migration changed the old file")
        left = sorted(path.name for path in self.db.parent.iterdir()
                      if "upgrade" in path.name)
        self.assertEqual(left, [],
                         "a failed migration left a half-applied copy behind")
        self.assertTrue(record.backup_path and Path(record.backup_path).exists(),
                        "the old file has no backup beside it")
        # the old release still opens and reads
        old = ledger.Ledger.open(self.db)
        self.addCleanup(old.close)
        self.assertEqual(len(old.events("ticket", "PROJ-1")), 3)
        self.assertTrue(old.verify_chain(old.connection()))
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM backups").fetchone()[0], 1)

    def test_a_successful_change_leaves_the_original_and_a_new_file(self):
        self.store()
        prepared = backup.prepare(self.db, at=NOW,
                                  backups_dir=self.tmp / "backups")
        before = sha256(self.db)
        record = backup.change_schema(self.db, self.GOOD, at=NOW,
                                      prepared=prepared)
        self.assertTrue(record.ok, record.error)
        self.assertEqual((record.version_from, record.version_to), (1, 2))
        self.assertNotEqual(record.new_path, str(self.db))
        self.assertEqual(sha256(self.db), before,
                         "the old file was written during the change")
        upgraded = schema.open_control(record.new_path, create=False,
                                       migrations=self.GOOD)
        self.addCleanup(upgraded.close)
        schema.verify(upgraded)
        self.assertEqual(upgraded.execute(
            "SELECT name FROM sqlite_master WHERE name='moved'").fetchone()[0],
            "moved")


class Rebuild(Base):
    """The recipe in `docs/steps/S2-P02.md`, proved on a guarded table."""

    def test_the_recipe_rebuilds_a_guarded_table_with_its_guards(self):
        store = self.store()
        store.connection().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        store.close()
        path = self.tmp / "state" / "copy.db"
        shutil.copy2(self.db, path)
        copy = schema.open_control(path)
        rebuilt = backup.rebuild_table(copy, "events")
        self.assertGreaterEqual(rebuilt, 4, "no index or trigger came back")
        copy.close()
        again = schema.open_control(path)
        self.addCleanup(again.close)
        schema.verify(again)
        # the guard is live again on every verb
        for statement in ("UPDATE events SET payload='x' WHERE id='EV-1'",
                          "DELETE FROM events WHERE id='EV-1'",
                          "INSERT OR REPLACE INTO events(id, seq, at, kind, "
                          "entity_type, entity_id) VALUES('EV-1', 1, 't', "
                          "'note', 'ticket', 'PROJ-1')"):
            with self.subTest(statement=statement.split()[0]):
                with self.assertRaises(sqlite3.IntegrityError):
                    again.execute(statement)
        self.assertEqual(again.execute("SELECT COUNT(*) FROM events"
                                       ).fetchone()[0], 3)
