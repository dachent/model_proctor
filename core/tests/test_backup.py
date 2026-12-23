#!/usr/bin/env python3
"""test_backup -- the hourly backup, the restore and the schema change.

Two rules, both from LED-1:

  * R24: a schema change runs on a copy; the old file and the old release stay
    until the new one completes a tick, and come back if it does not;
  * the hourly backup is the SQLite backup API, not a file copy (3.4): with
    `wal_autocheckpoint=0` and a non-empty `-wal`, a copy of the main file alone
    loses the committed rows while the backup has all of them.

The rebuild recipe and the fixture rows are in `test_backup_recipe.py`; both
files share `backup_kit.py`.

Run: python -m unittest discover -s core/tests -v
"""
from backup_kit import *  # noqa: F401,F403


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

    def test_a_store_without_a_record_is_refused_and_left_alone(self):
        """Point 5: a take never deletes or replaces what is at its destination."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        destination.parent.mkdir(parents=True)
        unfinished = ledger.Ledger.create(destination, at=NOW)
        unfinished.append(unfinished.connection(), ifc.Event(
            event_id="HALF-1", kind="note", entity_type="ticket",
            entity_id="PROJ-1", at=NOW), 0)
        unfinished.close()
        before = {path.name: sha256(path) for path in destination.parent.iterdir()}
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.take(store, destination, at=NOW)
        self.assertIn("store_exists", str(caught.exception))
        self.assertIn("without a record", str(caught.exception))
        after = {path.name: sha256(path) for path in destination.parent.iterdir()}
        self.assertEqual(after, before,
                         "a refused take changed what was at the destination")

    def test_a_take_that_loses_the_race_says_so(self):
        """Two takes to one destination: the loser does not report success."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        record = backup.take(store, destination, at=NOW)
        # somebody else's copy and record land on our destination afterwards
        other = ledger.Ledger.create(self.tmp / "other.db", at=NOW)
        other.append(other.connection(), ifc.Event(
            event_id="OTHER-1", kind="note", entity_type="ticket",
            entity_id="PROJ-1", at=NOW), 0)
        stolen = backup.take(other, self.tmp / "stolen.db", at=NOW)
        other.close()
        Path(destination).write_bytes(Path(stolen.path).read_bytes())
        Path(str(destination) + backup.RECORD_SUFFIX).write_text(
            Path(str(stolen.path) + backup.RECORD_SUFFIX).read_text(),
            encoding="utf-8")
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.take(store, destination, at=NOW)
        self.assertIn("store_exists", str(caught.exception))
        self.assertEqual(record.events, 3)

    def test_a_take_whose_record_was_overwritten_says_so(self):
        """Two takes at one destination: the loser must not report success."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        real = backup._read_record
        seen = []

        def lying(path):
            seen.append(path)
            return {"sha256": "0" * 64, "bytes": 1, "events": 1,
                    "head": "0" * 64}

        backup._read_record = lying
        try:
            with self.assertRaises(schema.SchemaRefused) as caught:
                backup.take(store, destination, at=NOW)
        finally:
            backup._read_record = real
        self.assertIn("store_exists", str(caught.exception))

    def test_a_temporary_copy_older_than_a_day_is_swept(self):
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        destination.parent.mkdir(parents=True)
        stale = destination.parent / (backup.TEMP_PREFIX + "deadbeefcafe-b0.db")
        stale.write_bytes(b"left by a kill")
        old = time.time() - 2 * backup.TEMPORARY_MAX_AGE_S
        os.utime(stale, (old, old))
        fresh = destination.parent / (backup.TEMP_PREFIX + "cafebabef00d-b0.db")
        fresh.write_bytes(b"a live take")
        foreign = destination.parent / (backup.TEMP_PREFIX + "notours.db")
        foreign.write_bytes(b"somebody else's file")
        os.utime(foreign, (old, old))
        backup.take(store, destination, at=NOW)
        self.assertFalse(stale.exists(), "a stale temporary copy was left")
        self.assertTrue(fresh.exists(),
                        "a temporary copy somebody may still be writing was swept")
        self.assertTrue(foreign.exists(),
                        "a `.tmp-` file that is not ours was swept")

    def test_a_store_cannot_be_backed_up_onto_itself(self):
        store = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            backup.take(store, self.db, at=NOW)
        self.assertEqual(len(self.ids()), 3, "the live store was disturbed")


    def test_a_store_that_appears_before_the_rename_stays_whole(self):
        """B3: nothing that was there is replaced."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        other = ledger.Ledger.create(self.tmp / "other.db", at=NOW)
        for number in range(1, 4):
            other.append(other.connection(), ifc.Event(
                event_id="O-%d" % number, kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW), number - 1)
        other.close()
        real = backup.os.rename

        def appears(first, second):
            if str(second) == str(destination):
                backup.os.rename = real
                os.replace(str(self.tmp / "other.db"), str(destination))
            return real(first, second)

        backup.os.rename = appears
        try:
            with self.assertRaises((schema.SchemaRefused, ifc.InterfaceRefused)):
                backup.take(store, destination, at=NOW)
        finally:
            backup.os.rename = real
        self.assertEqual(ledger.Ledger.open(destination).events("ticket",
                                                                "PROJ-1")[0]
                         .event_id, "O-1",
                         "the store that appeared was replaced or spoiled")

    def test_two_takes_at_one_destination_leave_one_whole_backup(self):
        """B3: the first keeps its file and its row; the second is refused."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        first = backup.take(store, destination, at=NOW, backup_id="one")
        digest = sha256(destination)
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.take(store, destination, at=NOW, backup_id="two")
        self.assertIn("store_exists", str(caught.exception))
        self.assertEqual(sha256(destination), digest, "the first backup moved")
        rows = [tuple(one) for one in store.connection().execute(
            "SELECT id FROM backups ORDER BY id")]
        self.assertEqual(rows, [("one",)], "the refused take registered a row")
        self.assertEqual(first.events, 3)

    def test_describing_what_is_at_the_destination_opens_nothing(self):
        """S5: name, size and time only — a foreign file is never opened."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"junk" * 100)
        real = schema.open_control
        opened = []

        def watching(path, *args, **kwargs):
            opened.append(str(path))
            return real(path, *args, **kwargs)

        schema.open_control = watching
        try:
            with self.assertRaises(schema.SchemaRefused) as caught:
                backup.take(store, destination, at=NOW)
        finally:
            schema.open_control = real
        self.assertIn("store_exists", str(caught.exception))
        self.assertIn("400 bytes", str(caught.exception))
        self.assertNotIn(str(destination), opened,
                         "_describe opened the file it was describing")

    def test_a_lone_wal_at_the_destination_refuses(self):
        """B3: a `-wal` beside the path is a store too."""
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"
        destination.parent.mkdir(parents=True)
        Path(str(destination) + "-wal").write_bytes(b"a store was here")
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.take(store, destination, at=NOW)
        self.assertIn("store_exists", str(caught.exception))
        self.assertTrue(Path(str(destination) + "-wal").exists(),
                        "a refused take touched the file that was there")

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
        self.assertEqual(sorted(self.trio_bytes()), sorted(before),
                         "a restore that read back the wrong store changed the "
                         "trio that was there")
        self.assertEqual(len(self.ids()), 4,
                         "the store the restore replaced was not put back")

    def test_a_missing_target_stays_missing_after_a_failed_read_back(self):
        """There was no target before: a failed restore must not leave one."""
        Path(self.db).unlink()
        before = sorted(self.trio_bytes())
        real = backup._inspect

        def lying(path):
            if Path(path) == self.db:
                return (99, "0" * 64)
            return real(path)

        backup._inspect = lying
        try:
            with self.assertRaises(schema.SchemaRefused):
                backup.restore(self.record_path, self.db, at=NOW, replace=True)
        finally:
            backup._inspect = real
        self.assertFalse(self.db.exists(),
                         "a failed restore left a store where there was none")
        self.assertEqual(sorted(self.trio_bytes()), before)

    def test_a_failed_undo_names_every_file_and_leaves_no_old_wal(self):
        """B2: order, stop and list — all three named, and where they lie."""
        before = self.trio_bytes()
        self.assertIn("control.db-wal", before, "the case needs the old WAL")
        real_replace = backup.os.replace
        real_inspect = backup._inspect
        held = {}

        def replace(first, second):
            real_replace(first, second)
            if str(second) == str(self.db) and ".tmp-" in str(first):
                # a reader of the *new* main file: the undo cannot put the old
                # one back, and must say so about every file
                held["handle"] = open(self.db, "rb")
                backup.os.replace = real_replace

        def inspect(path):
            if Path(path) == self.db:
                raise schema.SchemaRefused("integrity_failed", path, "forced")
            return real_inspect(path)

        backup.os.replace = replace
        backup._inspect = inspect
        try:
            with self.assertRaises(schema.SchemaRefused) as caught:
                backup.restore(self.record_path, self.db, at=NOW, replace=True)
        finally:
            backup.os.replace = real_replace
            backup._inspect = real_inspect
            held["handle"].close()
        detail = str(caught.exception)
        for name in ("control.db", "control.db-wal", "control.db-shm"):
            self.assertIn("lies at", detail)
            self.assertIn(name, detail)
        self.assertFalse(
            Path(str(self.db) + "-wal").exists()
            and Path(str(self.db) + "-wal").stat().st_size
            and not Path(str(self.db) + ".replaced").exists(),
            "an old WAL was left beside the new store")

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


if __name__ == "__main__":
    unittest.main()
