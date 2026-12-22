#!/usr/bin/env python3
"""test_backup_round2 — blocker B4 of review 2, and B7 for `rebuild_table`.

B4: `take` writes to a temporary name and renames it only after the copy is
complete, checked (integrity, schema, chain, event count and head equal to the
source's snapshot) and hashed; a failure leaves no file at the final name.
`restore` compares the recorded sha256, verifies the chain, refuses a store
older than recorded for that backup, keeps a copy of the store it replaces, and
replaces atomically. An empty or altered backup never gives "passed";
`replace=True` works over a corrupt target and keeps it.

Should-fix: `take` inside an open write transaction refuses at once;
`change_schema` leaves the original byte-identical also when no other connection
is open, and reports success and failure truthfully.

B7: `rebuild_table` works on every guarded table with rows and child rows in it,
from a store opened by the shipped function, and on any failure the original
stays intact with all its guards; the whole schema is compared with a fresh
store's and `foreign_key_check` runs.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import shutil
import subprocess
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, _HERE)

import backup  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema as schema  # noqa: E402

NOW = "2026-12-21T00:00:00"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-backup2-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"

    def store(self, path=None, events=3):
        store = ledger.Ledger.create(path or self.db, at=NOW)
        self.addCleanup(store.close)
        conn = store.connection()
        for number in range(1, events + 1):
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW), number - 1)
        return store


class Take(Base):
    def test_a_failed_copy_leaves_no_file_at_the_final_name(self):
        store = self.store()
        destination = self.tmp / "backups" / "b1.db"

        class Broken:
            def __init__(self, conn):
                self.conn = conn

            def backup(self, _dest):
                raise sqlite3.OperationalError("disk full")

            def __call__(self, *args, **kwargs):
                return self.conn(*args, **kwargs)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        class Wrapped:
            def __init__(self, store):
                self._store = store
                self._conn = store.connection()

            def connection(self):
                return Broken(self._conn)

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


class TakeAtomic(Base):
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
                           if "b1" in path.name) if destination.parent.exists()             else []
        self.assertTrue(all(name.startswith(".tmp-") for name in leftovers),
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


class SchemaChange(Base):
    BROKEN = tuple(schema.CONTROL_MIGRATIONS) + (
        schema.Migration(2, "broken", ("CREATE TABLE events (x)",)),)
    GOOD = tuple(schema.CONTROL_MIGRATIONS) + (
        schema.Migration(2, "add a table", ("CREATE TABLE moved (a TEXT)",)),)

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

    def test_a_successful_change_reports_the_new_file(self):
        store = self.store()
        store.close()
        prepared = backup.prepare(self.db, at=NOW,
                                  backups_dir=self.tmp / "backups")
        before = sha256(self.db)
        record = backup.change_schema(self.db, self.GOOD, at=NOW,
                                      prepared=prepared)
        self.assertTrue(record.ok, record.error)
        self.assertEqual(sha256(self.db), before)
        self.assertNotEqual(record.new_path, str(self.db))
        upgraded = schema.open_control(record.new_path, create=False,
                                       migrations=self.GOOD)
        self.addCleanup(upgraded.close)
        schema.verify(upgraded)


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
        import json
        parsed = json.loads(manifest.decode("utf-8"))
        self.blobs = {"docs/g0/manifest.json": manifest}
        for entry in parsed["scopes"]:
            self.blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()

    def read_blob(self, rev, path):
        return self.blobs[path]


class RebuildEvery(Base):
    """B7: every guarded table, with rows and children, from the shipped open."""

    def test_every_guarded_table_with_rows_and_children_rebuilds(self):
        for table in sorted(schema.GUARDS):
            with self.subTest(table=table):
                directory = Path(tempfile.mkdtemp(prefix="bvh-rb-"))
                self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
                path = directory / "control.db"
                store = ledger.Ledger.create(path, at=NOW)
                populate(store)
                conn = store.connection()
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
                fresh = schema.CONTROL_MIGRATIONS
                self.assertEqual(schema.schema_signature(conn),
                                 schema.expected_signature(fresh),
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
        with self.assertRaises(sqlite3.OperationalError):
            backup.rebuild_table(proxy, "events")
        after = schema.schema_signature(conn)
        self.assertEqual({key: after[key] for key in before if key in after},
                         before, "a failed rebuild changed the schema")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events"
                                      ).fetchone()[0], rows)
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        schema.verify(conn)


if __name__ == "__main__":
    unittest.main()
