#!/usr/bin/env python3
"""test_backup_round3 — blocker R5 and the should-fix list, round 3.

  * `Restore` — R5: a failed restore leaves the target whole, its `-wal` and
    `-shm` included, tested with a killed writer's WAL and a reader holding the
    file; a successful one removes the sidecars it replaced; a restore without
    its record file, and one whose record names another hash, are refused;
  * `Moving`  — a backup succeeds while others write, because the copy comes
    from one read snapshot;
  * `Rebuild` — the rebuild refuses inside an open transaction, restores the
    foreign-keys pragma, and its column list is the rule (the B6 mutant);
  * `Anchor`  — the local head comparison (the X2 mutant).

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import backup  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema as schema  # noqa: E402

NOW = "2026-12-21T00:00:00"

WRITER = r'''
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import ledger

path, ready = sys.argv[2:4]
store = ledger.Ledger.open(path)
conn = store.connection()
conn.execute("PRAGMA wal_autocheckpoint=0")
number = 0
open(ready, "w", encoding="utf-8").close()
deadline = time.time() + 30
while time.time() < deadline:
    try:
        store.append(conn, ifc.Event(event_id="W-%d" % number, kind="note",
                                     entity_type="ticket", entity_id="PROJ-1",
                                     at="2026-12-21T00:00:00"), number)
    except Exception:
        pass
    number += 1
    time.sleep(0.2)
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-backup3-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"

    def store(self, events=3):
        store = ledger.Ledger.create(self.db, at=NOW)
        self.addCleanup(store.close)
        for number in range(1, events + 1):
            store.append(store.connection(), ifc.Event(
                event_id="EV-%d" % number, kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW), number - 1)
        return store

    def ids(self, path=None):
        store = ledger.Ledger.open(path or self.db)
        try:
            return [event.event_id for event in store.events("ticket", "PROJ-1")]
        finally:
            store.close()


class Restore(Base):
    def killed_writer_wal(self):
        """A writer that commits and is then killed: its WAL stays behind."""
        worker = self.tmp / "writer.py"
        worker.write_text(WRITER, encoding="utf-8")
        ready = self.tmp / "ready"
        process = subprocess.Popen([sys.executable, str(worker),
                                    str(ROOT / "core"), str(self.db),
                                    str(ready)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.time() + 30
        while time.time() < deadline and not ready.exists():
            time.sleep(0.02)
        time.sleep(1.0)
        process.kill()
        process.wait(timeout=30)
        wal = Path(str(self.db) + "-wal")
        self.assertTrue(wal.exists() and wal.stat().st_size > 0,
                        "the killed writer left no WAL to protect")

    def test_a_failed_restore_leaves_the_target_and_its_sidecars_whole(self):
        store = self.store(events=0)
        self.killed_writer_wal()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        before = self.ids()
        self.assertTrue(before, "the killed writer's rows are readable")
        wal = Path(str(self.db) + "-wal")
        sidecars = sorted(path.name for path in self.db.parent.iterdir()
                          if path.name.startswith("control.db"))
        holder = open(self.db, "rb")          # a reader holds the file
        try:
            with self.assertRaises((ifc.InterfaceRefused, schema.SchemaRefused)):
                backup.restore(record.path, self.db, at=NOW, replace=True)
        finally:
            holder.close()
        self.assertEqual(self.ids(), before, "the target lost rows")
        after = sorted(path.name for path in self.db.parent.iterdir()
                       if path.name.startswith("control.db"))
        self.assertEqual(after, sidecars,
                         f"a failed restore changed the trio: {after}")

    def test_a_successful_restore_removes_the_sidecars_it_replaced(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        self.killed_writer_wal()
        store.append(store.connection(), ifc.Event(
            event_id="EV-LATE", kind="note", entity_type="ticket",
            entity_id="PROJ-1", at=NOW), 10 ** 6 if False else len(self.ids()))
        store.close()
        drill = backup.restore(record.path, self.db, at=NOW, replace=True)
        self.assertEqual(drill.outcome, "passed")
        self.assertEqual(self.ids(), ["EV-1", "EV-2", "EV-3"])
        stale = Path(str(self.db) + "-wal")
        self.assertTrue(not stale.exists() or stale.stat().st_size == 0,
                        "the restored store would be read with the old WAL")
        kept = sorted(self.db.parent.glob("control.db.replaced-*"))
        self.assertTrue(kept, "the replaced store was not kept")

    def test_a_restore_without_its_record_is_refused(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        Path(str(record.path) + backup.RECORD_SUFFIX).unlink()
        with self.assertRaises(schema.SchemaRefused):
            backup.restore(record.path, self.tmp / "restored" / "control.db",
                           at=NOW)

    def test_a_record_naming_another_hash_is_refused(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        sidecar = Path(str(record.path) + backup.RECORD_SUFFIX)
        text = json.loads(sidecar.read_text(encoding="utf-8"))
        text["sha256"] = "0" * 64
        sidecar.write_text(json.dumps(text), encoding="utf-8")
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.restore(record.path, self.tmp / "restored" / "control.db",
                           at=NOW)
        self.assertIn("backup_altered", str(caught.exception))


class Moving(Base):
    def test_a_backup_succeeds_while_others_write(self):
        store = self.store()
        worker = self.tmp / "writer.py"
        worker.write_text(WRITER, encoding="utf-8")
        ready = self.tmp / "ready"
        process = subprocess.Popen([sys.executable, str(worker),
                                    str(ROOT / "core"), str(self.db),
                                    str(ready)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 30
            while time.time() < deadline and not ready.exists():
                time.sleep(0.02)
            for number in range(6):
                destination = self.tmp / "backups" / ("b%d.db" % number)
                record = backup.take(store, destination, at=NOW)
                copy = ledger.Ledger.open(record.path)
                try:
                    self.assertTrue(copy.verify_chain(copy.connection()))
                    self.assertEqual(copy.chain_head(copy.connection())[0],
                                     record.events)
                finally:
                    copy.close()
        finally:
            process.kill()
            process.wait(timeout=30)


class Rebuild(Base):
    def populated(self):
        from test_backup_round2 import populate
        store = ledger.Ledger.create(self.tmp / "state" / "control.db", at=NOW)
        self.addCleanup(store.close)
        populate(store)
        return store

    def test_a_rebuild_refuses_inside_an_open_transaction(self):
        store = self.populated()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                backup.rebuild_table(conn, "events")
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        finally:
            conn.execute("ROLLBACK")
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_the_foreign_keys_pragma_comes_back_after_a_rebuild(self):
        store = self.populated()
        conn = store.connection()
        for table in ("events", "g0_manifest", "leases"):
            with self.subTest(table=table):
                backup.rebuild_table(conn, table)
                self.assertEqual(conn.execute("PRAGMA foreign_keys"
                                              ).fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA foreign_key_check"
                                              ).fetchall(), [])

    def test_the_rebuild_writes_the_stored_columns_only(self):
        """The B6 mutant: `SELECT *` in the table-to-copy step fails on a
        generated column (`g0_manifest` has one)."""
        store = self.populated()
        conn = store.connection()
        before = conn.execute("SELECT COUNT(*) FROM g0_manifest").fetchone()[0]
        generated = conn.execute("SELECT pusher_recorded FROM g0_manifest"
                                 ).fetchone()[0]
        self.assertGreater(before, 0)
        backup.rebuild_table(conn, "g0_manifest")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM g0_manifest"
                                      ).fetchone()[0], before)
        self.assertEqual(conn.execute("SELECT pusher_recorded FROM g0_manifest"
                                      ).fetchone()[0], generated,
                         "the generated column did not survive the rebuild")


class Anchor(Base):
    def test_the_local_head_that_disagrees_with_the_tracker_is_withheld(self):
        """The X2 mutant: the row names one head, the tracker holds another."""
        import anchor

        class Tracker:
            def __init__(self):
                self.comments = []

            def comment(self, key, body, intent_key):
                self.comments.append(ifc.Comment("c%d" % (len(self.comments) + 1),
                                                 "governor-bot", NOW, body,
                                                 intent_key))
                return ifc.Delivery("written",
                                    remote_id=self.comments[-1].comment_id,
                                    key=intent_key)

            def read_comments(self, key):
                return list(self.comments)

        store = ledger.Ledger.create(self.tmp / "state" / "control.db", at=NOW)
        self.addCleanup(store.close)
        for number in range(1, 4):
            store.append(store.connection(), ifc.Event(
                event_id="EV-%d" % number, kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW), number - 1)
        tracker = Tracker()
        first = anchor.post(store, tracker, "I", at=NOW, author="governor-bot")
        self.assertEqual(first.state, "confirmed")
        # the row is re-pointed at another head without re-chaining the log
        conn = store.connection()
        for name in ("anchors_guard_upd",):
            try:
                conn.execute("DROP TRIGGER " + name)
            except sqlite3.OperationalError:
                pass
        conn.execute("UPDATE anchors SET chain_head=? WHERE id=?",
                     ("f" * 64, first.anchor_id))
        result = anchor.post(store, tracker, "I", at=NOW, author="governor-bot")
        self.assertEqual(result.state, "withheld")
        self.assertIn("names head", result.detail)
