#!/usr/bin/env python3
"""test_backup_recipe -- the schema change and the rebuild of a guarded table.

LED-1 R24: a schema change runs on a copy; the old file and the old release stay
until the new one completes a tick, and come back if it does not. B7: the rebuild
works on every guarded table, with rows and child rows in it, from a store opened
by the shipped function, and a failure leaves the original with all its guards.

Run: python -m unittest discover -s core/tests -v
"""
from backup_kit import *  # noqa: F401,F403


class Guarded(Base):
    """Every public call of the module answers with a refusal, never a raw error."""

    def test_every_public_call_is_guarded(self):
        for name in ("take", "restore", "prepare", "change_schema",
                     "rebuild_table"):
            with self.subTest(call=name):
                call = getattr(backup, name)
                self.assertTrue(hasattr(call, "__wrapped__"),
                                f"{name} lost its guard")

    def test_a_sqlite_error_inside_prepare_is_a_refusal(self):
        store = self.store()
        store.close()
        real = ledger.Ledger.open

        def dying(path):
            raise sqlite3.OperationalError("database is locked")

        ledger.Ledger.open = dying
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                backup.prepare(self.db, at=NOW, backups_dir=self.tmp / "b")
        finally:
            ledger.Ledger.open = real
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)


class SchemaChange(Base):
    """The versions come from the migrations, so the next one does not break this."""

    CURRENT = max(one.version for one in schema.CONTROL_MIGRATIONS)
    NEXT = CURRENT + 1
    OLD = tuple(one for one in schema.CONTROL_MIGRATIONS
                if one.version < max(two.version
                                     for two in schema.CONTROL_MIGRATIONS))
    BROKEN = tuple(schema.CONTROL_MIGRATIONS) + (
        schema.Migration(NEXT, "broken", ("CREATE TABLE events (x)",)),)
    GOOD = tuple(schema.CONTROL_MIGRATIONS) + (
        schema.Migration(NEXT, "add a table",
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

    def test_a_migration_that_writes_before_it_fails_leaves_the_old_file_untouched(self):
        """LED-2#1 (audit-ja2): a copy that is written before the failure.

        The broken migration here creates a table and then fails, so a migration
        run on the original would leave that table behind: the byte comparison
        and the table check can tell the copy from the original.
        """
        self.store()
        prepared = backup.prepare(self.db, at=NOW,
                                  backups_dir=self.tmp / "backups")
        before = sha256(self.db)
        partial = tuple(schema.CONTROL_MIGRATIONS) + (
            schema.Migration(self.NEXT, "writes, then fails",
                             ("CREATE TABLE half (a TEXT)",
                              "CREATE TABLE events (x)")),)
        record = backup.change_schema(self.db, partial, at=NOW,
                                      prepared=prepared)
        self.assertFalse(record.ok, record)
        self.assertEqual(sha256(self.db), before,
                         "a migration that wrote before failing changed the old "
                         "file: the copy is the original")
        conn = sqlite3.connect(str(self.db))
        try:
            names = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertNotIn("half", names,
                         "the half-applied table is in the old release's file")

    def test_a_successful_change_leaves_the_original_and_a_new_file(self):
        self.store()
        prepared = backup.prepare(self.db, at=NOW,
                                  backups_dir=self.tmp / "backups")
        before = sha256(self.db)
        record = backup.change_schema(self.db, self.GOOD, at=NOW,
                                      prepared=prepared)
        self.assertTrue(record.ok, record.error)
        self.assertEqual((record.version_from, record.version_to),
                         (self.CURRENT, self.NEXT))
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

    def test_an_upgrade_without_a_record_is_refused(self):
        """Point 7: the upgrade is prepared by the OLD release, not by this one."""
        store = self.store()
        store.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.change_schema(self.db, self.GOOD, at=NOW)
        self.assertIn("upgrade_required", str(caught.exception))
        self.assertIn("prepare", str(caught.exception))
        self.assertEqual(len(self.ids()), 3, "the store was touched anyway")

    def test_a_real_old_store_upgrades_and_keeps_its_rows(self):
        """One real upgrade: the store as the previous version left it."""
        if not self.OLD:
            self.skipTest("there is no older version to upgrade from")
        path = self.db
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = schema.open_control(path, create=True, migrations=self.OLD)
        store = ledger.Ledger(conn=conn)
        try:
            for number in range(1, 4):
                store.append(conn, ifc.Event(
                    event_id="EV-%d" % number, kind="note",
                    entity_type="ticket", entity_id="PROJ-1", at=NOW),
                    number - 1)
        finally:
            conn.close()
        self.assertEqual(schema.version_of(path), self.CURRENT - 1)
        # `prepare` is the OLD release's job: it knows the old schema
        real = schema.CONTROL_MIGRATIONS
        schema.CONTROL_MIGRATIONS = self.OLD
        try:
            prepared = backup.prepare(path, at=NOW,
                                      backups_dir=self.tmp / "backups")
        finally:
            schema.CONTROL_MIGRATIONS = real
        result = backup.change_schema(path, schema.CONTROL_MIGRATIONS, at=NOW,
                                      prepared=prepared)
        self.assertTrue(result.ok, result.error)
        self.assertEqual((result.version_from, result.version_to),
                         (self.CURRENT - 1, self.CURRENT))
        upgraded = schema.open_control(result.new_path, create=False)
        try:
            self.assertEqual([row[0] for row in upgraded.execute(
                "SELECT id FROM events WHERE entity_id='PROJ-1' ORDER BY seq")],
                ["EV-1", "EV-2", "EV-3"], "the rows did not come across")
        finally:
            upgraded.close()

    def test_a_record_of_another_store_is_refused(self):
        """S3: the record must be this store's, its file there, its hash right."""
        store = self.store()
        store.close()
        other = ledger.Ledger.create(self.tmp / "state" / "other.db", at=NOW)
        other.append(other.connection(), ifc.Event(
            event_id="O-1", kind="note", entity_type="ticket",
            entity_id="PROJ-1", at=NOW), 0)
        other.close()
        stranger = backup.prepare(self.tmp / "state" / "other.db", at=NOW)
        with self.assertRaises(schema.SchemaRefused) as caught:
            backup.change_schema(self.db, self.GOOD, at=NOW, prepared=stranger)
        self.assertIn("upgrade_required", str(caught.exception))
        mine = backup.prepare(self.db, at=NOW)
        Path(mine.path).unlink()
        with self.assertRaises(schema.SchemaRefused) as gone:
            backup.change_schema(self.db, self.GOOD, at=NOW, prepared=mine)
        self.assertIn("upgrade_required", str(gone.exception))
        self.assertIn("gone", str(gone.exception))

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


class RebuildQuotedName(unittest.TestCase):
    """A table whose stored CREATE quotes its name rebuilds as one that does not.

    SQLite stores `CREATE TABLE "name"` after an `ALTER ... RENAME`, which is how
    a migration that rebuilds a table leaves it; the rebuild must find the name in
    either spelling, and a text that names no table is refused.
    """

    def store(self, quoted):
        import sqlite3
        import tempfile
        from pathlib import Path as _Path
        directory = _Path(tempfile.mkdtemp(prefix="bvh-quoted-"))
        self.addCleanup(__import__("shutil").rmtree, directory, ignore_errors=True)
        conn = sqlite3.connect(str(directory / "control.db"), isolation_level=None)
        self.addCleanup(conn.close)
        name = '"quoted_table"' if quoted else "plain_table"
        conn.execute("CREATE TABLE %s (id TEXT PRIMARY KEY NOT NULL, v TEXT)"
                     % name)
        conn.execute("INSERT INTO %s(id, v) VALUES('a', 'b')"
                     % ('"quoted_table"' if quoted else "plain_table"))
        conn.execute("CREATE TRIGGER %s_guard BEFORE DELETE ON %s "
                     "BEGIN SELECT RAISE(ABORT, 'no'); END"
                     % ("quoted_table" if quoted else "plain_table",
                        '"quoted_table"' if quoted else "plain_table"))
        return conn, "quoted_table" if quoted else "plain_table"

    def test_a_quoted_and_a_plain_name_both_rebuild(self):
        import backup
        for quoted in (False, True):
            with self.subTest(quoted=quoted):
                conn, table = self.store(quoted)
                guards = backup.rebuild_table(conn, table)
                self.assertEqual(guards, 1)
                rows = conn.execute("SELECT id, v FROM %s" % table).fetchall()
                self.assertEqual([tuple(row) for row in rows], [("a", "b")],
                                 "the rebuild lost the row")

    def test_a_create_that_names_no_table_is_refused(self):
        import backup
        import interfaces as ifc
        conn, table = self.store(False)
        conn.execute("ALTER TABLE plain_table RENAME TO plain_table_x")
        with self.assertRaises(Exception) as caught:
            backup.rebuild_table(conn, "plain_table")
        self.assertTrue(isinstance(caught.exception, ifc.InterfaceRefused)
                        or "schema_incomplete" in str(caught.exception))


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


if __name__ == "__main__":
    unittest.main()
