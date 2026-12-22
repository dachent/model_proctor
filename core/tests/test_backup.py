#!/usr/bin/env python3
"""test_backup — P02 acceptance items `led-1-failed-schema-change-old-release`
and `led-1-backup-is-the-sqlite-api`.

Two rules, both from LED-1:

  * R24: a schema change runs on a copy; the old file and the old release stay
    until the new one completes a tick, and come back if it does not. The test
    fails the migration, then shows the original byte-identical, still readable,
    with no half copy left behind;
  * the hourly backup is the SQLite backup API, not a file copy (3.4). The test
    makes the difference visible: with `wal_autocheckpoint=0` and a non-empty
    `-wal`, copying the main file alone loses the committed rows.

The rest of the file is the round-2/round-3 list: `take` renames only a checked
copy, writes its record under a temporary name first, sweeps what a kill left
and refuses to record a copy it cannot check; `restore` refuses an altered or
sidecarred backup, moves the target's whole trio aside (a missing main file
included), puts every moved file back when a move fails — naming the ones it
could not — verifies the restored store against the record after the replace and
only then says `passed`; `rebuild_table` works on every guarded table with rows
and children, keeps its savepoint inside the try and its `foreign_keys` in a
`finally`, and refuses a row whose foreign key is missing.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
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

    def ids(self, path=None):
        store = ledger.Ledger.open(path or self.db)
        try:
            return [event.event_id for event in store.events("ticket", "PROJ-1")]
        finally:
            store.close()

    def trio(self):
        return sorted(path.name for path in self.db.parent.iterdir()
                      if path.name.startswith("control.db"))


class BackupApi(Base):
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


class Take(Base):
    def test_a_failed_copy_leaves_no_file_at_the_final_name(self):
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"

        class Broken:
            def __init__(self, conn):
                self.conn = conn

            def backup(self, _dest):
                raise sqlite3.OperationalError("disk full")

            def __getattr__(self, name):
                return getattr(self.conn, name)

        class Wrapped:
            def __init__(self, store):
                self._store = store
                self._conn = store.connection()

            def connection(self):
                return Broken(self._conn)

            def unit(self, *args, **kwargs):
                return self._store.unit(*args, **kwargs)

            def append(self, *args, **kwargs):
                return self._store.append(*args, **kwargs)

            def chain_head(self, conn):
                return self._store.chain_head(conn)

        wrapped = Wrapped(store)
        with self.assertRaises(schema.SchemaRefused):
            backup.take(wrapped, destination, at=NOW)
        self.assertFalse(destination.exists(),
                         "a failed backup left a file at the final name")
        leftovers = sorted(path.name for path in destination.parent.iterdir()
                           if "b1" in path.name)
        self.assertEqual(leftovers, [], f"a temporary copy was left: {leftovers}")

    def test_take_refuses_inside_an_open_write_transaction(self):
        store = self.store()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        finally:
            conn.execute("ROLLBACK")
        self.assertFalse((self.tmp / "backups" / "b1.db").exists())

    def test_the_record_carries_the_count_and_the_head(self):
        store = self.store()
        seq, head = store.chain_head(store.connection())
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        self.assertEqual((record.events, record.head), (seq, head))
        self.assertEqual(record.sha256, sha256(record.path))

    def test_a_copy_that_is_not_the_snapshot_is_refused(self):
        """The copy is checked before it is renamed (the unchecked-copy mutant)."""
        store = self.store()

        class Empty:
            """`backup` returns happily after copying nothing at all."""

            def __init__(self, conn):
                self.conn = conn

            def backup(self, _dest):
                return None

            def __getattr__(self, name):
                return getattr(self.conn, name)

        class Wrapped:
            def __init__(self, store):
                self._store = store

            def connection(self):
                return Empty(self._store.connection())

            def chain_head(self, conn):
                return self._store.chain_head(self._store.connection())

        destination = self.tmp / "backups" / "b1.db"
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.take(Wrapped(store), destination, at=NOW)
        self.assertIn("backup_incomplete", str(caught.exception))
        self.assertFalse(destination.exists())

    def test_a_copy_that_cannot_be_recorded_leaves_nothing_at_the_final_name(self):
        store = self.store()

        class Unrecorded:
            def __init__(self, store):
                self._store = store

            def connection(self):
                return self._store.connection()

            def chain_head(self, conn):
                return self._store.chain_head(conn)

            def unit(self, *args, **kwargs):
                return self._store.unit(*args, **kwargs)

            def append(self, *args, **kwargs):
                raise ifc.InterfaceRefused("Ledger", "append", ifc.LOCK_HELD,
                                           "another writer holds the store")

        destination = self.tmp / "backups" / "b1.db"
        with self.assertRaises(ifc.InterfaceRefused):
            backup.take(Unrecorded(store), destination, at=NOW)
        self.assertFalse(destination.exists(),
                         "a take that could not record its copy left the file")
        self.assertFalse(Path(str(destination)
                              + backup.RECORD_SUFFIX).exists())

    def test_a_store_without_a_record_is_named_and_replaced(self):
        """A kill between the two renames leaves the store without its record."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        destination.parent.mkdir(parents=True)
        unfinished = ledger.Ledger.create(destination, at=NOW)
        unfinished.append(unfinished.connection(), ifc.Event(
            event_id="HALF-1", kind="note", entity_type="ticket",
            entity_id="PROJ-1", at=NOW), 0)
        unfinished.close()
        record = backup.take(store, destination, at=NOW)
        self.assertEqual(record.events, 3)
        payload = json.loads(store.connection().execute(
            "SELECT payload FROM events WHERE entity_id=?",
            (record.backup_id,)).fetchone()[0])
        self.assertIn("b1.db", payload["swept"],
                      "the store without a record was not named")

    def test_a_temporary_copy_older_than_a_day_is_swept(self):
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        destination.parent.mkdir(parents=True)
        stale = destination.parent / (backup.TEMP_PREFIX + "deadbeef-b0.db")
        stale.write_bytes(b"left by a kill")
        old = time.time() - 2 * backup.TEMPORARY_MAX_AGE_S
        os.utime(stale, (old, old))
        fresh = destination.parent / (backup.TEMP_PREFIX + "cafe-b0.db")
        fresh.write_bytes(b"a live take")
        backup.take(store, destination, at=NOW)
        self.assertFalse(stale.exists(), "a stale temporary copy was left")
        self.assertTrue(fresh.exists(),
                        "a temporary copy somebody may still be writing was swept")

    def test_a_store_cannot_be_backed_up_onto_itself(self):
        store = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            backup.take(store, self.db, at=NOW)
        self.assertEqual(len(self.ids()), 3, "the live store was disturbed")


WORKER = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import backup, ledger

store = ledger.Ledger.open(sys.argv[2])


class Dying:
    """The copy dies mid-way, as a killed process or a full disk would."""

    def __init__(self, real):
        self.real = real

    def backup(self, destination):
        os._exit(9)

    def __getattr__(self, name):
        return getattr(self.real, name)


class Store:
    def __init__(self, real):
        self.real = real

    def connection(self):
        return Dying(self.real.connection())

    def append(self, *args, **kwargs):
        return self.real.append(*args, **kwargs)

    def chain_head(self, conn):
        return self.real.chain_head(conn)


backup.take(Store(store), sys.argv[3], at="2026-12-21T00:00:00")
'''

KILLER = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import backup

target, source, stop = sys.argv[2], sys.argv[3], int(sys.argv[4])
trio = {str(target), str(target) + "-wal", str(target) + "-shm"}
real = os.replace
moves = [0]


def dying(first, second):
    result = real(first, second)
    if str(first) in trio:
        moves[0] += 1
        if moves[0] == stop:
            os._exit(7)
    return result


backup.os.replace = dying
backup.restore(source, target, at="2026-12-21T00:00:00", replace=True)
'''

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
    time.sleep(0.1)
'''


UNRECORDED = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import backup, ledger

store = ledger.Ledger.open(sys.argv[2])
backup._write_record = lambda *args, **kwargs: os._exit(8)
backup.take(store, sys.argv[3], at="2026-12-21T00:00:00")
'''


class TakeAtomic(Base):
    def test_a_take_killed_before_it_writes_its_record_leaves_no_store(self):
        """The record is written under a temporary name **before** the rename."""
        store = self.store()
        store.close()
        worker = self.tmp / "unrecorded.py"
        worker.write_text(UNRECORDED, encoding="utf-8")
        destination = self.tmp / "backups" / "b1.db"
        killed = subprocess.run([sys.executable, str(worker), str(ROOT / "core"),
                                 str(self.db), str(destination)],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(killed.returncode, 8, killed.stderr)
        self.assertFalse(destination.exists(),
                         "the store was renamed into place before its record")

    def test_a_copy_killed_mid_way_leaves_nothing_at_the_final_name(self):
        store = self.store()
        worker = self.tmp / "dying.py"
        worker.write_text(WORKER, encoding="utf-8")
        destination = self.tmp / "backups" / "b1.db"
        subprocess.run([sys.executable, str(worker), str(ROOT / "core"),
                        str(self.db), str(destination)], check=False,
                       capture_output=True)
        self.assertFalse(destination.exists(),
                         "a copy that died half-way is at the final name")
        leftovers = sorted(path.name for path in destination.parent.iterdir()
                           if "b1" in path.name) if destination.parent.exists() else []
        self.assertTrue(all(name.startswith(backup.TEMP_PREFIX)
                            for name in leftovers),
                        f"a partial copy is visible under a real name: "
                        f"{leftovers}")


class RestoreRules(Base):
    def test_an_altered_backup_never_passes(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        handle = sqlite3.connect(record.path, isolation_level=None)
        triggers = [row[0] for row in handle.execute(
            "SELECT sql FROM sqlite_master WHERE name IN "
            "('events_no_update', 'events_guard_upd')")]
        handle.execute("DROP TRIGGER events_no_update")
        handle.execute("DROP TRIGGER events_guard_upd")
        handle.execute("UPDATE events SET payload='{\"evil\":1}' WHERE id='EV-2'")
        for sql in triggers:
            handle.execute(sql)
        handle.close()
        target = self.tmp / "restored" / "control.db"
        with self.assertRaises((ifc.InterfaceRefused, schema.SchemaRefused)):
            backup.restore(record.path, target, at=NOW)
        self.assertFalse(target.exists())

    def test_an_empty_backup_never_passes(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        Path(record.path).write_bytes(b"")
        with self.assertRaises(schema.SchemaRefused):
            backup.restore(record.path, self.tmp / "restored" / "control.db",
                           at=NOW)

    def test_a_store_older_than_the_record_is_refused(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        # the bytes are the recorded ones, the record says the backup held more
        sidecar = Path(str(record.path) + backup.RECORD_SUFFIX)
        text = json.loads(sidecar.read_text(encoding="utf-8"))
        text["events"] = int(text["events"]) + 1
        sidecar.write_text(json.dumps(text), encoding="utf-8")
        with self.assertRaises((ifc.InterfaceRefused, schema.SchemaRefused)) as caught:
            backup.restore(record.path, self.tmp / "restored" / "control.db",
                           at=NOW)
        self.assertIn("older", str(caught.exception).lower())

    def test_restore_keeps_a_copy_of_what_it_replaced(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        store.append(store.connection(), ifc.Event(
            event_id="EV-LATE", kind="note", entity_type="ticket",
            entity_id="PROJ-1", at=NOW), 3)
        store.close()
        before = sha256(self.db)
        drill = backup.restore(record.path, self.db, at=NOW, replace=True)
        self.assertEqual(drill.outcome, "passed")
        replaced = sorted(self.db.parent.glob("control.db.replaced-*"))
        self.assertEqual(len(replaced), 1,
                         f"the replaced store was not kept: {replaced}")
        self.assertEqual(sha256(replaced[0]), before)
        restored = ledger.Ledger.open(self.db)
        self.addCleanup(restored.close)
        self.assertEqual([event.event_id for event in
                          restored.events("ticket", "PROJ-1")],
                         ["EV-1", "EV-2", "EV-3"])

    def test_replace_works_over_a_corrupt_target_and_keeps_it(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        store.close()
        self.db.write_bytes(b"not a database" * 100)
        corrupt = self.db.read_bytes()
        drill = backup.restore(record.path, self.db, at=NOW, replace=True)
        self.assertEqual(drill.outcome, "passed")
        kept = sorted(self.db.parent.glob("control.db.replaced-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_bytes(), corrupt)
        restored = ledger.Ledger.open(self.db)
        self.addCleanup(restored.close)
        self.assertEqual(len(restored.events("ticket", "PROJ-1")), 3)

    def test_restore_onto_itself_is_refused(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        with self.assertRaises(ifc.InterfaceRefused):
            backup.restore(record.path, record.path, at=NOW, replace=True)

    def test_a_backup_with_a_non_empty_wal_is_refused(self):
        store = self.store()
        record = backup.take(store, self.tmp / "backups" / "b1.db", at=NOW)
        handle = sqlite3.connect(record.path, isolation_level=None)
        handle.execute("PRAGMA wal_autocheckpoint=0")
        handle.execute("UPDATE schema_meta SET value='EVIL' WHERE key="
                       "(SELECT min(key) FROM schema_meta WHERE "
                       "key<>'schema_version')")
        wal = Path(str(record.path) + "-wal")
        wal_bytes = wal.read_bytes()
        main = Path(record.path).read_bytes()
        handle.close()
        Path(record.path).write_bytes(main)
        wal.write_bytes(wal_bytes)
        self.assertTrue(wal.exists() and wal.stat().st_size,
                        "the case needs a WAL that really is not empty")
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.restore(record.path, self.tmp / "restored" / "control.db",
                           at=NOW)
        self.assertIn("backup_altered", str(caught.exception))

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


class Restore(Base):
    """A failed restore leaves the target whole — one frozen trio, many cases.

    The seed (a store with three events, its backup, and the `-wal`/`-shm` a
    killed writer left) is built once; every case copies the three files, which
    is what a killed writer leaves behind and what a clean close would take
    away.
    """

    @classmethod
    def setUpClass(cls):
        cls.frozen = Path(tempfile.mkdtemp(prefix="bvh-trio-"))
        directory = cls.frozen / "seed"
        directory.mkdir()
        seed = directory / "control.db"
        store = ledger.Ledger.create(seed, at=NOW)
        try:
            for number in range(1, 4):
                store.append(store.connection(), ifc.Event(
                    event_id="EV-%d" % number, kind="note",
                    entity_type="ticket", entity_id="PROJ-1", at=NOW),
                    number - 1)
            backup.take(store, cls.frozen / "b1.db", at=NOW)
            worker = cls.frozen / "writer.py"
            worker.write_text(WRITER, encoding="utf-8")
            ready = cls.frozen / "ready"
            process = subprocess.Popen(
                [sys.executable, str(worker), str(ROOT / "core"), str(seed),
                 str(ready)], stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            deadline = time.time() + 30
            while time.time() < deadline and not ready.exists():
                time.sleep(0.02)
            time.sleep(0.35)
            process.kill()
            process.wait(timeout=30)
            members = [seed] + [Path(str(seed) + suffix)
                                for suffix in ("-wal", "-shm")]
            assert Path(str(seed) + "-wal").stat().st_size,                 "the killed writer left no WAL to protect"
            cls.frozen_bytes = {path.name: path.read_bytes() for path in members}
        finally:
            store.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.frozen, ignore_errors=True)

    def setUp(self):
        super().setUp()
        self.db.parent.mkdir(parents=True, exist_ok=True)
        for name, data in type(self).frozen_bytes.items():
            (self.db.parent / name).write_bytes(data)
        self.record_path = self.tmp / "backups" / "b1.db"
        self.record_path.parent.mkdir(parents=True)
        shutil.copy2(type(self).frozen / "b1.db", self.record_path)
        shutil.copy2(str(type(self).frozen / "b1.db") + backup.RECORD_SUFFIX,
                     str(self.record_path) + backup.RECORD_SUFFIX)

    def trio_bytes(self):
        """Every member of the trio as bytes, without opening the database."""
        return {path.name: sha256(path) for path in
                [self.db] + [Path(str(self.db) + suffix)
                             for suffix in ("-wal", "-shm")]
                if path.exists()}

    def test_a_failed_restore_leaves_the_target_and_its_sidecars_whole(self):
        """A reader on the main file, on the `-wal`, or on the `-shm`."""
        before = self.trio_bytes()
        for member in ("control.db", "control.db-wal", "control.db-shm"):
            with self.subTest(holder=member):
                self.assertIn(member, before, f"the case needs {member}")
                holder = open(str(self.db.parent / member), "rb")
                try:
                    with self.assertRaises(
                            (ifc.InterfaceRefused, schema.SchemaRefused)):
                        backup.restore(self.record_path, self.db, at=NOW,
                                       replace=True)
                finally:
                    holder.close()
                self.assertEqual(self.trio_bytes(), before,
                                 f"a failed restore did not put the trio back "
                                 f"(a handle on {member}): the main file, or a "
                                 f"file that moved before the one that failed, "
                                 f"was left aside")

    def test_a_sidecar_of_a_missing_target_is_moved_aside(self):
        """R5: the stale WAL of a lost main file must not be picked up."""
        Path(self.db).unlink()                 # the main file is lost ...
        self.assertTrue(Path(str(self.db) + "-wal").stat().st_size,
                        "... and its WAL still holds rows")
        drill = backup.restore(self.record_path, self.db, at=NOW)
        self.assertEqual(drill.outcome, "passed")
        self.assertEqual(self.ids(), ["EV-1", "EV-2", "EV-3"],
                         "the stale WAL was read into the restored store")
        self.assertTrue(sorted(self.db.parent.glob(
            "control.db.replaced-*-wal")),
            "the stale WAL was not kept aside")

    def test_a_successful_restore_removes_the_sidecars_it_replaced(self):
        drill = backup.restore(self.record_path, self.db, at=NOW, replace=True)
        self.assertEqual(drill.outcome, "passed")
        self.assertEqual(self.ids(), ["EV-1", "EV-2", "EV-3"])
        stale = Path(str(self.db) + "-wal")
        self.assertTrue(not stale.exists() or stale.stat().st_size == 0,
                        "the restored store would be read with the old WAL")
        kept = sorted(self.db.parent.glob("control.db.replaced-*"))
        self.assertTrue(kept, "the replaced store was not kept")

    def test_a_restore_that_reads_back_another_store_is_refused(self):
        """The restored store is compared with the record *after* the replace."""
        before = self.trio_bytes()
        real = backup._inspect

        def lying(path):
            if Path(path) == self.db:
                return (99, "0" * 64)
            return real(path)

        backup._inspect = lying
        try:
            with self.assertRaises(schema.SchemaRefused) as caught:
                backup.restore(self.record_path, self.db, at=NOW, replace=True)
        finally:
            backup._inspect = real
        self.assertIn("restore_failed", str(caught.exception))
        self.assertEqual(self.trio_bytes(), before,
                         "a restore that read back the wrong store left it there")

    def test_a_restore_killed_between_the_moves_is_retried_into_the_right_store(self):
        killer = self.tmp / "killer.py"
        killer.write_text(KILLER, encoding="utf-8")
        for stop in (1, 2):
            with self.subTest(stop=stop):
                for name, data in type(self).frozen_bytes.items():
                    (self.db.parent / name).write_bytes(data)
                killed = subprocess.run(
                    [sys.executable, str(killer), str(ROOT / "core"),
                     str(self.db), str(self.record_path), str(stop)],
                    capture_output=True, text=True, timeout=120)
                self.assertEqual(killed.returncode, 7, killed.stderr)
                drill = backup.restore(self.record_path, self.db, at=NOW,
                                       replace=True)
                self.assertEqual(drill.outcome, "passed")
                self.assertEqual(self.ids(), ["EV-1", "EV-2", "EV-3"],
                                 f"a retry after a kill at move {stop} restored "
                                 f"the wrong store")


class Moving(Base):
    def test_a_backup_succeeds_while_others_write(self):
        store = self.store()
        worker = self.tmp / "writer.py"
        worker.write_text(WRITER, encoding="utf-8")
        ready = self.tmp / "ready"
        process = subprocess.Popen([sys.executable, str(worker),
                                    str(ROOT / "core"), str(self.db),
                                    str(ready)],
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 30
            while time.time() < deadline and not ready.exists():
                time.sleep(0.02)
            for number in range(3):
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

    def test_the_original_is_byte_identical_with_no_other_connection_open(self):
        store = self.store()
        store.close()
        prepared = backup.prepare(self.db, at=NOW,
                                  backups_dir=self.tmp / "backups")
        before = sha256(self.db)
        record = backup.change_schema(self.db, self.BROKEN, at=NOW,
                                      prepared=prepared)
        self.assertFalse(record.ok)
        self.assertEqual(sha256(self.db), before,
                         "a failed change altered the old file: " + record.error)
        self.assertNotIn("CHANGED", record.error)
        again = ledger.Ledger.open(self.db)
        self.addCleanup(again.close)
        self.assertEqual(len(again.events("ticket", "PROJ-1")), 3)

    def test_a_change_that_moves_the_original_is_reported_as_failed(self):
        """The truthfulness mutant: "ok" is never said over a moved file."""
        store = self.store()
        store.close()
        prepared = backup.prepare(self.db, at=NOW,
                                  backups_dir=self.tmp / "backups")

        class Result:
            new_path = str(self.tmp / "new.db")
            version_from = 1
            version_to = 2

        real = schema.upgrade_with_copy

        def moving(path, migrations=None):
            with open(path, "ab") as handle:
                handle.write(b"\0")
            return Result()

        schema.upgrade_with_copy = moving
        try:
            record = backup.change_schema(self.db, self.GOOD, at=NOW,
                                          prepared=prepared)
        finally:
            schema.upgrade_with_copy = real
        self.assertFalse(record.ok, "a change that moved the original said ok")
        self.assertIn("CHANGED", record.error)


def populate(store):
    """A row in every table that can hold one, with its children in place."""
    conn = store.connection()
    suite = __import__("contract_suite")
    suite.seed(store)
    store.create_mission(conn, "M-1", "a mission")
    store.create_ticket(conn, "T-1", "a ticket")
    store.open_run(conn, "RUN-1", "PROJ-1")
    store.record_attempt(conn, "ATT-1", "RUN-1", 1, "OPEN")
    store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64, state="VERIFIED")
    store.record_plan_round(conn, "RND-1", "P-1", 1, "h" * 64, "PASS", 2)
    store.record_ab_run(conn, "A-1", "A", "t", "m" * 64, status="complete")
    store.record_ab_run(conn, "B-1", "B", "t2", "m" * 64, status="complete")
    store.record_verdict(conn, "V-1", "s", "A-1", "t", "FAIL", ["p"],
                         b_run="B-1", b_tree_sha="t2",
                         items=[("I-1", "p", "changed")])
    store.waiver(conn, "W-1", "V-1", "p", "C-1", "the owner's waiver")
    store.import_manifest(conn, ReplyHost(), "dachent/model_proctor", "main",
                          "a" * 40, at=NOW)
    conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, state, "
                 "target, key_placement, body_hash, created_by, created_at) "
                 "VALUES('i', 'bvh:i', 'comment', 'WRITTEN', 't', 'k', 'b', "
                 "'g', 't')")
    conn.execute("INSERT INTO remote_write_results(intent_id, outcome) VALUES("
                 "'i', 'LANDED')")
    conn.execute("UPDATE remote_write_intents SET state='CONFIRMED' "
                 "WHERE intent_id='i'")
    conn.execute("INSERT INTO leases(id, kind, scope, owner_id, class_name, "
                 "tmp_dir, granted_at, ends_at, state) VALUES('L-1', 'worktree', "
                 "'wt-1', 'run-1', 'wt', 'tmp', 't', 't2', 'held')")
    conn.execute("INSERT INTO lease_processes(lease_id, pid, created_at) VALUES("
                 "'L-1', 1, 't')")
    conn.execute("INSERT INTO slot_leases(id, lane, session_id, agent, "
                 "lease_id, taken_at, ends_at, state) VALUES('S-1', 's1/a', "
                 "'sid', 'a', 'L-1', 't', 't2', 'held')")
    conn.execute("INSERT INTO grants(id, scope, state, source_id, source_kind, "
                 "created_at) VALUES('G-1', 'merge', 'active', 'C-1', "
                 "'owner_comment', 't')")
    conn.execute("INSERT INTO owner_holds(id, scope, reason, source_id, state, "
                 "created_at) VALUES('H-1', 's', 'why', 'C-1', 'held', 't')")
    conn.execute("INSERT INTO hold_predicates(id, hold_id, seq, predicate_type, "
                 "due_at) VALUES('HP-1', 'H-1', 1, 'time', 't')")
    conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                 "opened_at) VALUES('IN-1', 'lane', 'target', 'rule', 'open', "
                 "'t')")
    conn.execute("INSERT INTO cap_readings(id, at, free_bytes, ram_bytes, "
                 "wt_bytes, cache_bytes, session_bytes, provider_in_flight, "
                 "provider_input_tokens, provider_source, incomplete) VALUES("
                 "'CR-1', 't', 1, 1, 1, 1, 1, 1, 1, 'config', 0)")
    # GOV-5: an unknown reading carries no numbers and no time (the CHECK)
    conn.execute("INSERT INTO usage(id, scope, usage_state) VALUES('U-1', "
                 "'s1/a', 'unknown')")
    conn.execute("INSERT INTO sessions(sid, name, lane, sprint, imported_at, "
                 "state) VALUES('SESS-1', '>> s1/a', 's1/a', 's1', 't', "
                 "'imported')")
    conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, state) "
                 "VALUES('AN-1', 't', 1, 'h', 'posted')")
    conn.execute("INSERT INTO backups(id, at, path, sha256, bytes, integrity_ok) "
                 "VALUES('BK-1', 't', 'p', 's', 1, 1)")
    conn.execute("INSERT INTO restore_drills(id, at, backup_id, outcome) VALUES("
                 "'RD-1', 't', 'BK-1', 'passed')")
    conn.execute("INSERT INTO receipts(id, ticket_key, run_id, acceptance_item, "
                 "assignment_id, provider_kind, provider_id, origin, input_hash, "
                 "artifact_hash, tree_hash, observed_tree_hash, terminal_status, "
                 "verified_tree, usage_state, issued_by, issued_at, "
                 "evidence_hash) VALUES('R-1', 'PROJ-1', 'RUN-1', 'led-3', 'A-1', "
                 "'session', 'p-1', 'governor', 'i', 'a', 't', 't', 'passed', "
                 "'t', 'unknown', 'governor', 't', 'e')")
    return conn


class ReplyHost:
    def __init__(self):
        manifest = (ROOT / "docs/g0/manifest.json").read_bytes()
        parsed = json.loads(manifest.decode("utf-8"))
        self.blobs = {"docs/g0/manifest.json": manifest}
        for entry in parsed["scopes"]:
            self.blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()

    def read_blob(self, rev, path):
        return self.blobs[path]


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


class RebuildEvery(Base):
    """B7: every guarded table, with rows and children, from the shipped open."""

    def test_every_guarded_table_with_rows_and_children_rebuilds(self):
        directory = Path(tempfile.mkdtemp(prefix="bvh-rb-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "control.db"
        store = ledger.Ledger.create(path, at=NOW)
        populate(store)
        conn = store.connection()
        for table in sorted(schema.GUARDS):
            with self.subTest(table=table):
                before_rows = conn.execute(
                    "SELECT COUNT(*) FROM %s" % table).fetchone()[0]
                self.assertGreater(before_rows, 0,
                                   f"the fixture has no row in {table}")
                backup.rebuild_table(conn, table)
                after_rows = conn.execute(
                    "SELECT COUNT(*) FROM %s" % table).fetchone()[0]
                self.assertEqual(after_rows, before_rows,
                                 f"{table} lost rows in the rebuild")
                self.assertEqual(conn.execute("PRAGMA foreign_key_check"
                                              ).fetchall(), [])
                self.assertEqual(schema.schema_signature(conn),
                                 schema.expected_signature(
                                     schema.CONTROL_MIGRATIONS),
                                 f"{table}'s rebuild changed the schema")
        store.close()
        again = schema.open_control(path)
        self.addCleanup(again.close)
        schema.verify(again)
        schema.verify_schema(again)

    def test_a_failed_rebuild_leaves_the_original_intact(self):
        directory = Path(tempfile.mkdtemp(prefix="bvh-rb2-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "control.db"
        store = ledger.Ledger.create(path, at=NOW)
        self.addCleanup(store.close)
        populate(store)
        conn = store.connection()
        before = schema.schema_signature(conn)

        class Interrupted:
            """The store refuses the second copy, as a disk error would."""

            def __init__(self, real):
                self.real = real
                self.inserts = 0

            def execute(self, sql, *args):
                if sql.startswith("INSERT INTO \"events\""):
                    self.inserts += 1
                    if self.inserts == 1:
                        raise sqlite3.OperationalError("disk I/O error")
                return self.real.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.real, name)

        proxy = Interrupted(conn)
        rows = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        with self.assertRaises(ifc.InterfaceRefused):
            backup.rebuild_table(proxy, "events")
        after = schema.schema_signature(conn)
        self.assertEqual({key: after[key] for key in before if key in after},
                         before, "a failed rebuild changed the schema")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events"
                                      ).fetchone()[0], rows)
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        schema.verify(conn)
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1,
                         "the failed rebuild left foreign keys off")

    def test_a_rebuild_refuses_a_row_whose_foreign_key_is_missing(self):
        """`foreign_key_check` is part of the recipe, not a decoration."""
        directory = Path(tempfile.mkdtemp(prefix="bvh-rb3-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "control.db"
        store = ledger.Ledger.create(path, at=NOW)
        self.addCleanup(store.close)
        populate(store)
        conn = store.connection()
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("INSERT INTO restore_drills(id, at, backup_id, outcome) "
                     "VALUES('RD-ORPHAN', 't', 'NO-SUCH-BACKUP', 'passed')")
        before = schema.schema_signature(conn)
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.rebuild_table(conn, "restore_drills")
        self.assertIn("rebuild_failed", str(caught.exception))
        self.assertEqual(
            {key: schema.schema_signature(conn)[key] for key in before},
            before, "a refused rebuild changed the schema")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM restore_drills"
                                      ).fetchone()[0], 2)

    def test_a_rebuild_refuses_inside_an_open_transaction(self):
        store = ledger.Ledger.create(self.tmp / "state" / "control.db", at=NOW)
        self.addCleanup(store.close)
        populate(store)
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
        store = ledger.Ledger.create(self.tmp / "state" / "control.db", at=NOW)
        self.addCleanup(store.close)
        populate(store)
        conn = store.connection()
        for table in ("events", "g0_manifest", "leases"):
            with self.subTest(table=table):
                backup.rebuild_table(conn, table)
                self.assertEqual(conn.execute("PRAGMA foreign_keys"
                                              ).fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA foreign_key_check"
                                              ).fetchall(), [])

    def test_the_rebuild_writes_the_stored_columns_only(self):
        """The B6 mutant: `SELECT *` in the copy step fails on a generated
        column (`g0_manifest` has one)."""
        store = ledger.Ledger.create(self.tmp / "state" / "control.db", at=NOW)
        self.addCleanup(store.close)
        populate(store)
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


if __name__ == "__main__":
    unittest.main()
