#!/usr/bin/env python3
"""control.db / trace.db: versioned, fail-closed, and closed where it must be.

What this suite pins, in the order the plan puts it:

  * a store of another version, of an unknown shape, unreadable or zero-byte
    **refuses** — none of them opens as an empty database, and creation is
    explicit (A3, A17);
  * a right-version file is compared object by object (tables, columns, indexes,
    triggers) with what the migrations produce (A4);
  * every text key is NOT NULL, every closed column carries a CHECK generated
    from the one vocabulary, and events are append-only with both revisions on a
    state change (A5, A6, A13, A14);
  * the register, receipts, leases, A/B, definitional and incident rules the
    reviewers reproduced (A1, A2 is in `test_incidents_store`, A7-A12, A16);
  * a migration runs on a copy, a failed one leaves the original byte-identical,
    a rebuild of a referenced table works, and concurrent first opens all
    succeed or wait (A17).

Every database here is created under a temporary directory.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import state_schema as schema  # noqa: E402


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def column_info(conn, table):
    return {row[1]: row for row in
            conn.execute(f"PRAGMA table_info({table})").fetchall()}


def index_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    return {row[0] for row in rows}


def trigger_names(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'"
                        ).fetchall()
    return {row[0] for row in rows}


def table_sql(conn, table):
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND "
                       "name=?", (table,)).fetchone()
    return row[0] if row else ""


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-schema-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.trace = self.tmp / "sessions" / "sid" / "trace.db"

    def open(self, path=None, **kwargs):
        kwargs.setdefault("create", True)
        conn = schema.open_control(path or self.db, **kwargs)
        self.addCleanup(conn.close)
        return conn

    def fresh_control(self):
        return self.open()

    def add_ticket(self, conn, key="PROJ-1", state="CODING"):
        conn.execute("INSERT INTO tickets(key, title, state, opened_at, updated_at) "
                     "VALUES(?, 'a ticket', ?, '2026-12-21T00:00:00', "
                     "'2026-12-21T00:00:00')", (key, state))


class VersionTest(_Base):
    def test_a_new_store_is_created_at_the_code_version(self):
        conn = self.fresh_control()
        self.assertEqual(schema.version_of(self.db), schema.CONTROL_VERSION)
        row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'"
                           ).fetchone()
        self.assertEqual(int(row[0]), schema.CONTROL_VERSION)

    def test_a_trace_store_is_created_with_its_own_migrations(self):
        conn = schema.open_trace(self.trace, create=True)
        self.addCleanup(conn.close)
        self.assertEqual(schema.version_of(self.trace), schema.TRACE_VERSION)
        schema.require_tables(conn, schema.TRACE_REQUIRED_TABLES["led-6"])

    def test_a_newer_file_refuses_to_open(self):
        schema.open_control(self.db, create=True).close()
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'",
                     (str(schema.CONTROL_VERSION + 1),))
        conn.commit()
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "schema_newer")

    def test_an_older_file_refuses_and_names_the_copy_rule(self):
        schema.open_control(self.db, create=True).close()
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE schema_meta SET value='0' WHERE key='schema_version'")
        conn.commit()
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "upgrade_required")
        self.assertIn("upgrade_with_copy", caught.exception.detail)

    def test_verify_refuses_a_store_whose_integrity_check_is_not_ok(self):
        class Rows:
            def fetchall(self):
                return [("row 3 missing from index ix_events",)]

        class Broken:
            def execute(self, sql, *args):
                return Rows()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.verify(Broken())
        self.assertEqual(caught.exception.code, "integrity_failed")

    def test_a_foreign_database_with_no_meta_refuses(self):
        self.db.parent.mkdir(parents=True)
        conn = sqlite3.connect(str(self.db))
        conn.execute("CREATE TABLE widgets (id INTEGER)")
        conn.commit()
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "schema_unknown")

    def test_an_unreadable_file_refuses_as_unreadable(self):
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"this is not a sqlite database\n" * 40)
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "store_unreadable")

    def test_a_zero_byte_file_refuses_without_creation(self):
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"")
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "store_unreadable")

    def test_a_zero_byte_file_refuses_even_when_creation_is_asked_for(self):
        """A3: only a path that does not exist may be created."""
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"")
        before = sha256(self.db)
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db, create=True)
        self.assertEqual(caught.exception.code, "store_unreadable")
        self.assertEqual(sha256(self.db), before, "the refused file changed")

    def test_creation_is_explicit(self):
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "store_missing")
        self.assertFalse(self.db.exists())

    def test_a_refused_file_keeps_its_bytes_and_its_journal_mode(self):
        """A17: the file is inspected before it is switched to WAL."""
        self.db.parent.mkdir(parents=True)
        conn = sqlite3.connect(str(self.db))
        conn.execute("CREATE TABLE widgets (id INTEGER)")
        conn.commit()
        conn.execute("PRAGMA journal_mode=delete")
        conn.close()
        before = sha256(self.db)
        with self.assertRaises(schema.SchemaRefused):
            schema.open_control(self.db)
        self.assertEqual(sha256(self.db), before)
        mode = sqlite3.connect(str(self.db)).execute(
            "PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode, "delete")

    def test_a_refused_newer_file_keeps_its_wal(self):
        schema.open_control(self.db, create=True).close()
        conn = sqlite3.connect(str(self.db), isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'",
                     (str(schema.CONTROL_VERSION + 1),))
        before = sha256(self.db)
        wal = Path(str(self.db) + "-wal")
        self.assertTrue(wal.is_file())
        wal_before = sha256(wal)
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "schema_newer")
        self.assertEqual(sha256(self.db), before)
        self.assertTrue(wal.is_file(), "the refused file lost its -wal")
        self.assertEqual(sha256(wal), wal_before)

    def test_a_directory_is_not_a_store(self):
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.tmp)
        self.assertEqual(caught.exception.code, "store_unreadable")

    def test_a_store_missing_a_required_table_refuses_by_name(self):
        conn = self.fresh_control()
        conn.execute("DROP TABLE receipts")
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.require_tables(conn, schema.REQUIRED_TABLES["led-3"])
        self.assertEqual(caught.exception.code, "schema_incomplete")
        self.assertIn("receipts", caught.exception.detail)

    def test_a_healthy_store_passes_its_integrity_check(self):
        self.assertTrue(schema.verify(self.fresh_control()))

    def test_pragmas_are_the_ones_the_storage_contract_names(self):
        conn = self.fresh_control()
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 2)
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_version_of_a_path_that_is_not_a_store_refuses(self):
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"garbage" * 100)
        with self.assertRaises(schema.SchemaRefused):
            schema.version_of(self.db)

    def test_a_file_that_is_not_a_database_leaves_no_connection_open(self):
        """The read-only open that fails is closed, not left to a later GC.

        A caller that keeps the refusal keeps every object in its traceback,
        so a connection this open made and did not close stays open with it.
        """
        from unittest import mock

        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"this is not a sqlite database\n" * 40)
        made = []
        real = sqlite3.connect

        def counted(*args, **kwargs):
            conn = real(*args, **kwargs)
            made.append(conn)
            return conn

        with mock.patch.object(schema.sqlite3, "connect", counted):
            with self.assertRaises(schema.SchemaRefused) as caught:
                schema.version_of(self.db)
        self.assertEqual(caught.exception.code, "store_unreadable")
        self.assertTrue(made, "no connection was made: the test proves nothing")
        for conn in made:
            with self.assertRaises(sqlite3.ProgrammingError,
                                   msg="a refused open left its connection open"):
                conn.execute("SELECT 1")

    def test_concurrent_first_opens_all_succeed_or_wait(self):
        """A17: none reports a healthy store as unreadable."""
        results = []
        barrier = threading.Barrier(4)

        def one(path):
            try:
                barrier.wait(timeout=10)
                schema.open_control(path, create=True).close()
                results.append("ok")
            except Exception as exc:  # noqa: BLE001 - the point is the outcome
                results.append(f"{type(exc).__name__}: {exc}")

        for _ in range(3):
            threads = [threading.Thread(target=one, args=(self.db,))
                       for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(results, ["ok"] * 12, results)
        self.assertEqual(schema.version_of(self.db), schema.CONTROL_VERSION)


class SchemaComparisonTest(_Base):
    """A4: every object, not only the table names."""

    def test_a_dropped_index_refuses(self):
        conn = self.fresh_control()
        conn.execute("DROP INDEX events_cas")
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "schema_incomplete")
        self.assertIn("events_cas", caught.exception.detail)

    def test_a_dropped_column_refuses(self):
        conn = self.fresh_control()
        conn.execute("ALTER TABLE grants DROP COLUMN revoked_at")
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertIn("grants", caught.exception.detail)

    def test_an_extra_table_refuses(self):
        conn = self.fresh_control()
        conn.execute("CREATE TABLE zzz (a)")
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertIn("zzz", caught.exception.detail)

    def test_a_changed_check_refuses(self):
        conn = self.fresh_control()
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("CREATE TRIGGER events_no_update BEFORE UPDATE ON events "
                     "BEGIN SELECT RAISE(ABORT, 'changed'); END")
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertIn("events_no_update", caught.exception.detail)

    def test_the_expected_signature_comes_from_the_migrations(self):
        expected = schema.expected_signature()
        self.assertIn(("table", "events"), expected)
        self.assertIn(("index", "events_cas"), expected)
        self.assertIn(("trigger", "events_no_update"), expected)


class KeyAndTypeTest(_Base):
    """A5 and A13: text keys are NOT NULL and numbers are numbers."""

    def test_every_text_primary_key_is_not_null(self):
        conn = self.fresh_control()
        for table in schema.ALL_CONTROL_TABLES + schema.ALL_TRACE_TABLES:
            info = column_info(conn, table)
            if not info:
                conn2 = schema.open_trace(self.trace, create=True)
                info = column_info(conn2, table)
            for name, row in info.items():
                if row[5] and str(row[2]).upper() == "TEXT":
                    with self.subTest(table=table, column=name):
                        self.assertEqual(row[3], 1,
                                         f"{table}.{name} is a text key and may "
                                         "hold NULL")

    def test_a_null_text_key_is_refused(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO events(id, seq, at, kind, entity_type, "
                         "entity_id) VALUES(NULL, 1, 't', 'state', 'ticket', 'T')")

    def test_a_text_number_is_refused(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO missions(id, name, state, revision, "
                         "created_at, updated_at) VALUES('m', 'n', 'ACTIVE', "
                         "'abc', 't', 't')")

    def test_a_negative_count_is_refused(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO cap_decisions(id, at, cap, terms, paused, "
                         "reasons) VALUES('c', 't', -1, '[]', 0, '[]')")

    def test_a_nullable_number_may_be_absent_but_not_text(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        conn.execute("INSERT INTO runs(id, ticket_key, attempt_no, state, "
                     "created_at) VALUES('r', 'PROJ-1', 1, 'ACTIVE', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO runs(id, ticket_key, attempt_no, state, "
                         "created_at) VALUES('r2', 'PROJ-1', 'two', 'ACTIVE', 't')")


class ClosedListTest(_Base):
    """A6: every closed column carries a CHECK from the one vocabulary."""

    OPEN_BY_DESIGN = {"events": {"state_from", "state_to"}}
    SUFFIXES = ("state", "status", "kind", "outcome", "verdict")

    def test_every_closed_column_has_a_check(self):
        conn = self.fresh_control()
        missing = []
        for table in schema.ALL_CONTROL_TABLES:
            sql = " ".join(table_sql(conn, table).split())
            allowed = self.OPEN_BY_DESIGN.get(table, set())
            for name, row in column_info(conn, table).items():
                if str(row[2]).upper() != "TEXT":
                    continue
                if not any(name.endswith(suffix) for suffix in self.SUFFIXES):
                    continue
                if name in allowed:
                    continue
                if f"{name} IN (" not in sql:
                    missing.append(f"{table}.{name}")
        self.assertEqual(missing, [], "a closed column without a CHECK")

    def test_check_transition_names_an_unknown_state(self):
        with self.assertRaises(schema.StateRefused) as caught:
            schema.check_transition("mission", "CREATED", "unclassified")
        self.assertEqual(caught.exception.code, "unknown_state")

    def test_check_transition_names_an_illegal_pair(self):
        with self.assertRaises(schema.StateRefused) as caught:
            schema.check_transition("mission", "COMPLETE", "ACTIVE")
        self.assertEqual(caught.exception.code, "illegal_transition")

    def test_a_state_outside_the_list_is_refused(self):
        conn = self.fresh_control()
        for table, values in (
                ("missions", "INSERT INTO missions(id, name, state, created_at, "
                             "updated_at) VALUES('m', 'n', ?, 't', 't')"),
                ("tickets", "INSERT INTO tickets(key, title, state, opened_at, "
                            "updated_at) VALUES('T', 't', ?, 't', 't')")):
            with self.subTest(table=table):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(values, ("unclassified",))

    def test_the_ticket_predicate_speaks_the_ticket_vocabulary(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO owner_holds(id, scope, reason, source_id, "
                     "state, created_at) VALUES('H', 's', 'r', 'C', 'held', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO hold_predicates(id, hold_id, seq, "
                         "predicate_type, ticket_key, ticket_state) VALUES('P', "
                         "'H', 1, 'ticket_status', 'T', 'banana')")

    def test_the_plan_state_is_closed(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO plans(id, ticket_key, locator, digest, "
                         "digest_source, state, created_at) VALUES('p', 'PROJ-1', "
                         "'l', 'd', 'x', 'NOWHERE', 't')")

    def test_the_loop_and_restore_states_are_closed(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO loop_state(loop_id, session_id, spec_hash, "
                         "state, updated_at) VALUES('l', 's', 'h', 'confused', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO restore_drills(id, at, outcome) VALUES"
                         "('d', 't', 'maybe')")


class EventTest(_Base):
    """LED-1: unique ids, one event per revision, append-only, both revisions."""

    def insert(self, conn, event_id, revision_after, entity_id="T1", **extra):
        values = {"id": event_id, "kind": "state", "entity_type": "ticket",
                  "entity_id": entity_id}
        if extra.get("state_from") or extra.get("state_to"):
            values["revision_after"] = revision_after
        values.update(extra)
        keys = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        conn.execute(f"INSERT INTO events({keys}, seq, at) VALUES({marks}, "
                     f"(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), 't')",
                     tuple(values.values()))

    def test_a_duplicate_event_id_is_refused(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, "EV-1", 2)

    def test_a_second_event_claiming_one_revision_is_refused(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 1, state_from="PLAN_DRAFT",
                    state_to="PLAN_PUBLISHED", revision_before=0)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, "EV-2", 1, state_from="PLAN_DRAFT",
                        state_to="PLAN_PUBLISHED", revision_before=0,
                        entity_id="T1")

    def test_a_state_change_without_both_revisions_is_refused(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, "EV-9", 3, state_from="DONE", state_to="CODING")

    def test_a_state_change_with_both_revisions_is_stored(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 2, state_from="CODING", state_to="VERIFY",
                    revision_before=1)

    def test_a_creation_event_is_allowed_at_the_first_revision_only(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 0, state_from=None, state_to="PLAN_DRAFT",
                    revision_before=0)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, "EV-2", 5, state_from=None, state_to="PLAN_DRAFT",
                        revision_before=0, entity_id="T2")

    def test_events_are_append_only(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 1)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE events SET state_to='X' WHERE id='EV-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM events WHERE id='EV-1'")

    def test_the_cas_index_exists(self):
        self.assertIn("events_cas", index_names(self.fresh_control()))


class UsageTest(_Base):
    """GOV-5: UNKNOWN is a state, never a zero."""

    def insert(self, conn, **values):
        row = {"id": "U-1", "scope": "turn", "usage_state": "unknown"}
        row.update(values)
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO usage({keys}) VALUES({marks})", tuple(row.values()))

    def test_unknown_is_stored_as_null(self):
        conn = self.fresh_control()
        self.insert(conn)
        stored = conn.execute("SELECT input_tokens, output_tokens, "
                              "credit_remaining FROM usage").fetchone()
        self.assertEqual(tuple(stored), (None, None, None))

    def test_unknown_cannot_carry_a_zero(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, input_tokens=0)

    def test_reported_needs_a_number_and_a_time(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, usage_state="reported",
                        reported_at="2026-12-21T00:00:00")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, usage_state="reported", input_tokens=10)

    def test_reported_takes_a_zero_when_it_is_a_report(self):
        conn = self.fresh_control()
        self.insert(conn, usage_state="reported", input_tokens=0, output_tokens=0,
                    reported_at="2026-12-21T00:00:00")

    def test_a_text_or_negative_number_is_refused(self):
        conn = self.fresh_control()
        for value in ("UNKNOWN", -5):
            with self.subTest(value=value):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.insert(conn, usage_state="reported",
                                reported_at="t", input_tokens=value)


class LeaseConstraintTest(_Base):
    """STO-2, GOV-6 and A9."""

    def acquire(self, conn, lease_id="L-1", kind="suite", scope="suite",
                state="held", owner="run-1"):
        conn.execute(
            "INSERT INTO leases(id, kind, scope, owner_id, granted_at, ends_at, "
            "state) VALUES(?, ?, ?, ?, 't', 't', ?)",
            (lease_id, kind, scope, owner, state))

    def test_one_run_holds_a_scope_at_a_time(self):
        conn = self.fresh_control()
        self.acquire(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.acquire(conn, lease_id="L-2")

    def test_a_suite_and_an_ab_run_on_one_scope_exclude_each_other(self):
        conn = self.fresh_control()
        self.acquire(conn, kind="suite", scope="full")
        with self.assertRaises(sqlite3.IntegrityError):
            self.acquire(conn, lease_id="L-2", kind="ab", scope="full")

    def test_after_release_the_next_run_takes_it(self):
        conn = self.fresh_control()
        self.acquire(conn)
        conn.execute("UPDATE leases SET state='released', released_at='t', "
                     "release_owner_id='run-1' WHERE id='L-1'")
        self.acquire(conn, lease_id="L-2")

    def test_an_expired_lease_still_holds_its_scope(self):
        conn = self.fresh_control()
        self.acquire(conn)
        conn.execute("UPDATE leases SET state='expired' WHERE id='L-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.acquire(conn, lease_id="L-2")
        conn.execute("UPDATE leases SET state='reclaimed' WHERE id='L-1'")
        self.acquire(conn, lease_id="L-2")

    def test_a_release_names_its_owner(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO leases(id, kind, scope, owner_id, "
                         "granted_at, ends_at, state) VALUES('L', 'suite', 's', "
                         "'o', 't', 't', 'released')")

    def test_a_process_may_have_an_unreadable_creation_time(self):
        conn = self.fresh_control()
        self.acquire(conn)
        conn.execute("INSERT INTO lease_processes VALUES('L-1', 5, NULL, 'suite')")
        self.assertIsNone(conn.execute("SELECT created_at FROM lease_processes"
                                       ).fetchone()[0])

    def test_every_resource_kind_is_a_lease(self):
        conn = self.fresh_control()
        for index, kind in enumerate(schema.LEASE_KINDS):
            with self.subTest(kind=kind):
                self.acquire(conn, lease_id=f"K-{index}", kind=kind,
                             scope=f"scope-{index}")
        conn.execute("INSERT INTO leases(id, kind, scope, owner_id, granted_at, "
                     "ends_at, state) VALUES('X', 'spaceship', 's', 'o', 't', "
                     "'t', 'held')") if False else None
        with self.assertRaises(sqlite3.IntegrityError):
            self.acquire(conn, lease_id="K-X", kind="spaceship", scope="s")

    def test_a_repo_key_is_case_insensitive(self):
        conn = self.fresh_control()
        self.acquire(conn, kind="remote_write", scope="Dachent/Repo")
        with self.assertRaises(sqlite3.IntegrityError):
            self.acquire(conn, lease_id="L-2", kind="remote_write",
                         scope="dachent/repo")

    def test_only_one_slot_is_held_per_session(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO slot_leases(id, lane, session_id, taken_at, "
                     "state) VALUES('S-1', 's1/a', 'sid', 't', 'held')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO slot_leases(id, lane, session_id, taken_at, "
                         "state) VALUES('S-2', 's1/a', 'sid', 't', 'held')")


class RegisterConstraintTest(_Base):
    """AUT-1, AUT-2, AUT-7 and A7/A12."""

    def add_hold(self, conn, hold_id="H-1"):
        conn.execute("INSERT INTO owner_holds(id, scope, reason, source_id, "
                     "state, created_at) VALUES(?, 's1', 'a reason', 'C-1', "
                     "'held', 't')", (hold_id,))

    def add_grant(self, conn, grant_id="G-1", **values):
        row = {"id": grant_id, "scope": "merge", "state": "active",
               "source_id": "C-1", "source_kind": "owner_comment",
               "created_at": "t"}
        row.update(values)
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO grants({keys}) VALUES({marks})",
                     tuple(row.values()))

    def test_a_predicate_outside_the_vocabulary_is_refused(self):
        conn = self.fresh_control()
        self.add_hold(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO hold_predicates(id, hold_id, seq, "
                         "predicate_type, ticket_key, ticket_state) VALUES('P', "
                         "'H-1', 1, 'expression', 'T', 'DONE')")

    def test_a_predicate_has_no_free_expression_column(self):
        conn = self.fresh_control()
        names = columns(conn, "hold_predicates")
        for banned in ("expression", "predicate", "sql", "text"):
            self.assertNotIn(banned, names)

    def test_a_typed_predicate_needs_its_own_operand(self):
        conn = self.fresh_control()
        self.add_hold(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO hold_predicates(id, hold_id, seq, "
                         "predicate_type) VALUES('P', 'H-1', 1, 'ticket_status')")

    def test_a_released_hold_names_its_release(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO owner_holds(id, scope, reason, source_id, "
                         "state, created_at) VALUES('H', 's', 'r', 'C', "
                         "'released', 't')")

    def test_a_relay_grant_is_never_active(self):
        """AUT-2: a relay may start reversible work; it approves nothing."""
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_grant(conn, source_kind="relay", relay_session="s",
                           relay_seq=1)
        self.add_grant(conn, grant_id="G-2", state="pending", source_kind="relay",
                       relay_session="s", relay_seq=1)

    def test_a_relay_grant_carries_its_session_and_sequence(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_grant(conn, source_kind="relay", state="pending")

    def test_a_grant_can_be_outcome_unknown(self):
        """4.3 S2 R11: a grant used after a restore is held as OUTCOME_UNKNOWN."""
        conn = self.fresh_control()
        self.add_grant(conn, state="OUTCOME_UNKNOWN")

    def test_a_grant_is_consumed_once(self):
        conn = self.fresh_control()
        self.add_grant(conn)
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:01', consumed_event_id='A', "
                     "action_id='merge-1' WHERE id='G-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:02', "
                         "consumed_event_id='B' WHERE id='G-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET consumed_at=NULL WHERE id='G-1'")

    def test_a_revoked_grant_cannot_be_consumed(self):
        conn = self.fresh_control()
        self.add_grant(conn, state="revoked")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-1'")

    def test_only_one_live_grant_per_source_and_scope(self):
        conn = self.fresh_control()
        self.add_grant(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_grant(conn, grant_id="G-2")

    def test_a_manifest_grant_names_its_manifest(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_grant(conn, source_kind="g0_manifest")

    def test_a_manifest_records_repo_ref_sha_and_pusher(self):
        conn = self.fresh_control()
        names = columns(conn, "g0_manifest")
        for name in ("repo", "ref", "sha", "pusher"):
            self.assertIn(name, names)

    def test_a_definitional_ruling_closes_only_on_a_candidate(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO definitional_rulings(id, question, "
                         "owner_verbatim, condition_state, created_at) VALUES("
                         "'D', 'q', 'the rule', 'CLOSED', 't')")

    def test_a_closed_ruling_needs_a_discriminating_measurement(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO definitional_rulings(id, question, "
                     "owner_verbatim, condition_state, created_at) VALUES('D', "
                     "'q', 'the rule', 'OPEN', 't')")
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C', 'D', 'a', 'A')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE definitional_rulings SET condition_state='CLOSED', "
                         "chosen_candidate='a', closed_at='t' WHERE id='D'")

    def test_a_condition_records_when_it_was_met_and_its_evidence(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO definitional_rulings(id, question, "
                         "owner_verbatim, condition_text, condition_state, "
                         "chosen_candidate, closed_at, created_at) VALUES('D', "
                         "'q', 'rule', 'when X', 'CLOSED', 'a', 't', 't')")

    def test_a_refused_measurement_can_be_run_again(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO definitional_rulings(id, question, "
                     "owner_verbatim, condition_state, created_at) VALUES('D', "
                     "'q', 'the rule', 'OPEN', 't')")
        base = ("INSERT INTO measurements(id, definitional_id, attempt_no, "
                "script_path, script_sha256, script_commit, run_by, started_at, "
                "ended_at, discriminating, refused_reason) VALUES(?, 'D', ?, "
                "'s.py', 'abc', 'c', 'gov', 't', 't', ?, ?)")
        conn.execute(base, ("M-1", 1, None, "crashed"))
        conn.execute(base, ("M-2", 2, 1, None))

    def test_a_non_discriminating_measurement_carries_its_refusal(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO definitional_rulings(id, question, "
                     "owner_verbatim, condition_state, created_at) VALUES('D', "
                     "'q', 'the rule', 'OPEN', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO measurements(id, definitional_id, attempt_no,"
                         " script_path, script_sha256, script_commit, run_by, "
                         "started_at, discriminating, refused_reason) VALUES('M', "
                         "'D', 1, 's.py', 'abc', 'c', 'gov', 't', 1, 'refused')")


class ReceiptShapeTest(_Base):
    """LED-3 and A8."""

    def receipt(self, conn, receipt_id="R-1", status="passed", tree="tree",
                origin="governor", **overrides):
        row = {
            "id": receipt_id, "ticket_key": "PROJ-1", "acceptance_item": "row 16",
            "assignment_id": "A-1", "provider_kind": "session",
            "provider_id": "sid", "origin": origin, "input_hash": "in",
            "artifact_hash": "art", "tree_hash": tree,
            "observed_tree_hash": tree, "terminal_status": status,
            "verified_tree": tree, "usage_state": "unknown",
            "issued_by": "governor", "issued_at": "t", "evidence_hash": "ev",
        }
        row.update(overrides)
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO receipts({keys}) VALUES({marks})",
                     tuple(row.values()))

    def test_a_receipt_missing_an_evidence_field_cannot_be_stored(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        for field in ("assignment_id", "provider_id", "origin", "input_hash",
                      "artifact_hash", "tree_hash", "terminal_status",
                      "verified_tree", "issued_by", "evidence_hash"):
            with self.subTest(field=field):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.receipt(conn, id="R-" + field, **{field: None})

    def test_a_receipt_has_one_ticket(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(conn, ticket_key=json.dumps(["PROJ-1", "PROJ-2"]))

    def test_a_receipt_is_for_the_tree_it_observed(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(conn, observed_tree_hash="other")

    def test_a_passed_receipt_verifies_its_own_tree(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(conn, verified_tree="other")

    def test_a_spool_origin_is_refused(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(conn, origin="spool")

    def test_a_code_host_run_is_a_provider(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        self.receipt(conn, provider_kind="code_host_run")

    def test_an_aborted_receipt_does_not_block_a_passed_one(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        self.receipt(conn, receipt_id="R-abort", status="aborted")
        self.receipt(conn, receipt_id="R-pass", status="passed")

    def test_at_most_one_passed_receipt_per_tree(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        self.receipt(conn, receipt_id="R-1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(conn, receipt_id="R-2")

    def test_a_reported_receipt_names_its_usage(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(conn, usage_state="reported")


class RemoteWriteTest(_Base):
    """LED-4: the intent, its key, its state and one result."""

    def intent(self, conn, intent_id="I-1", key=None, state="INTENDED"):
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, "
                     "state, target, key_placement, body_hash, created_by, "
                     "created_at) VALUES(?, ?, 'comment', ?, 't', 'body', 'h', "
                     "'gov', 't')",
                     (intent_id, key or f"bvh:{intent_id}", state))

    def test_a_key_must_carry_the_prefix(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.intent(conn, key="other:1")
        self.intent(conn)

    def test_one_result_per_intent(self):
        conn = self.fresh_control()
        self.intent(conn)
        conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                     "VALUES('I-1', 'LANDED')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                         "VALUES('I-1', 'NOT_FOUND')")

    def test_a_closed_intent_takes_no_result(self):
        conn = self.fresh_control()
        self.intent(conn, state="CONFIRMED")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                         "VALUES('I-1', 'LANDED')")

    def test_a_confirmed_write_does_not_go_back(self):
        conn = self.fresh_control()
        self.intent(conn, state="CONFIRMED")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE remote_write_intents SET state='INTENDED' "
                         "WHERE intent_id='I-1'")

    def test_the_intent_state_is_a_closed_lifecycle(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.intent(conn, state="MAYBE")

    def test_the_result_outcome_is_from_the_list(self):
        conn = self.fresh_control()
        self.intent(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                         "VALUES('I-1', 'maybe')")


class AbTest(_Base):
    """AB-1 and A11."""

    def run_row(self, conn, run_id, arm, tree=None):
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, status) "
                     "VALUES(?, ?, ?, 'm', 'complete')", (run_id, arm, tree or run_id))

    def verdict(self, conn, verdict_id="V-1", verdict="PASS", a="A-1", b="B-1",
                planted=1, repeat="A-2", **extra):
        conn.execute("INSERT OR IGNORE INTO ab_runs(id, arm, tree_sha, "
                     "manifest_hash, status) VALUES(?, 'A', ?, 'm', 'complete')",
                     (repeat, repeat))
        row = {"id": verdict_id, "sprint": "s1", "a_run": a, "b_run": b,
               "a_repeat_run": repeat, "a_tree_sha": a, "b_tree_sha": b,
               "verdict": verdict, "planted_checked": planted,
               "compared_paths": "[]", "created_at": "t"}
        row.update(extra)
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO ab_verdicts({keys}) VALUES({marks})",
                     tuple(row.values()))

    def test_a_pass_needs_both_arms(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.verdict(conn, b=None, b_tree_sha=None)

    def test_the_arms_are_in_their_right_columns(self):
        conn = self.fresh_control()
        self.run_row(conn, "B-1", "B")
        with self.assertRaises(sqlite3.IntegrityError):
            self.verdict(conn, a="B-1", b=None, b_tree_sha=None)

    def test_a_pass_needs_the_planted_difference_check(self):
        conn = self.fresh_control()
        self.run_row(conn, "A-1", "A")
        self.run_row(conn, "B-1", "B")
        with self.assertRaises(sqlite3.IntegrityError):
            self.verdict(conn, planted=0)

    def test_a_verdict_carries_the_repeated_a_the_tree_and_the_attempt(self):
        conn = self.fresh_control()
        names = columns(conn, "ab_verdicts")
        for name in ("a_repeat_run", "a_tree_sha", "attempt_no", "planted_checked"):
            self.assertIn(name, names)

    def test_a_waiver_names_its_verdict_and_is_never_transferable(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO waivers(id, item, owner_source_id, text, "
                         "created_at) VALUES('W', 'row 17', 'C-1', 't', 't')")
        self.run_row(conn, "A-1", "A")
        self.run_row(conn, "B-1", "B")
        self.verdict(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO waivers(id, verdict_id, item, "
                         "owner_source_id, text, created_at, transferable) VALUES"
                         "('W', 'V-1', 'row 17', 'C-1', 't', 't', 1)")
        conn.execute("INSERT INTO waivers(id, verdict_id, item, owner_source_id, "
                     "text, created_at) VALUES('W', 'V-1', 'row 17', 'C-1', 't', 't')")

    def test_per_item_results_are_recorded(self):
        conn = self.fresh_control()
        self.run_row(conn, "A-1", "A")
        self.run_row(conn, "B-1", "B")
        self.verdict(conn)
        conn.execute("INSERT INTO ab_items(id, verdict_id, path, result) VALUES"
                     "('I', 'V-1', 'out/a.json', 'changed')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO ab_items(id, verdict_id, path, result) "
                         "VALUES('I-2', 'V-1', 'out/b.json', 'maybe')")


class IncidentShapeTest(_Base):
    """A1: an open incident is unique on (lane, target), not on the target."""

    def test_two_lanes_may_hold_the_same_target(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('I-1', 's1/a', 'shared.txt', '[]', 'open', 't')")
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('I-2', 's1/b', 'shared.txt', '[]', 'open', 't')")

    def test_one_lane_holds_a_target_once(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('I-1', 's1/a', 'shared.txt', '[]', 'open', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                         "opened_at) VALUES('I-2', 's1/a', 'shared.txt', '[]', "
                         "'open', 't')")

    def test_a_closed_incident_names_its_record(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                         "opened_at) VALUES('I', 's1/a', 'f', '[]', 'closed', 't')")


class LoopStateTest(_Base):
    """A10: the loop state, the gate, the findings and the journals."""

    def test_the_loop_state_carries_the_hashes_the_drift_check_reads(self):
        conn = self.fresh_control()
        names = columns(conn, "loop_state")
        for name in ("session_id", "spec_hash", "prompt_sha256",
                     "template_sha256", "spec_path", "state", "job_seq",
                     "revision"):
            self.assertIn(name, names)

    def test_every_journal_field_has_a_column(self):
        conn = self.fresh_control()
        names = columns(conn, "journal_entries")
        for field in schema.JOURNAL_FIELDS["fields"]:
            self.assertIn(field, names, f"journal field {field} has no column")

    def test_two_runner_roots_that_number_from_zero_fit(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO journal_entries(id, source, journal_id, seq, at, "
                     "event) VALUES('J-1', 'runner', 'root-a', 0, 't', "
                     "'dispatch_open')")
        conn.execute("INSERT INTO journal_entries(id, source, journal_id, seq, at, "
                     "event) VALUES('J-2', 'runner', 'root-b', 0, 't', "
                     "'dispatch_open')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO journal_entries(id, source, journal_id, seq, "
                         "at, event) VALUES('J-3', 'runner', 'root-a', 0, 't', "
                         "'dispatch_open')")

    def test_the_journal_source_is_closed(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO journal_entries(id, source, journal_id, seq, "
                         "at, event) VALUES('J', 'somewhere', 'r', 1, 't', 'e')")

    def test_delivered_and_cleared_findings_have_a_table(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO loop_state(loop_id, session_id, spec_hash, "
                     "state, updated_at) VALUES('L', 's', 'h', 'bound', 't')")
        conn.execute("INSERT INTO loop_findings(id, loop_id, kind, key, first_seen) "
                     "VALUES('F-1', 'L', 'delivered', 'k1', 1)")
        conn.execute("INSERT INTO loop_findings(id, loop_id, kind, key, cleared_at,"
                     " reason) VALUES('F-2', 'L', 'cleared', 'k1', 2, 'fixed')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO loop_findings(id, loop_id, kind, key) "
                         "VALUES('F-3', 'L', 'maybe', 'k2')")

    def test_the_advancement_gate_records_its_decision(self):
        conn = self.fresh_control()
        names = columns(conn, "advancement_gate")
        for name in ("stop_unresolved", "job0_stale", "last_decision_at",
                     "allowed", "reason"):
            self.assertIn(name, names)


class SessionTest(_Base):
    """A16: the resume hash issued, the unread reason, the manifest."""

    def test_a_session_records_the_resume_it_was_given(self):
        conn = self.fresh_control()
        names = columns(conn, "sessions")
        for name in ("resume_issued_hash", "resume_issued_at", "bootstrap_line",
                     "lease_state"):
            self.assertIn(name, names)

    def test_an_owner_message_records_why_it_was_unread(self):
        conn = schema.open_trace(self.trace, create=True)
        self.addCleanup(conn.close)
        self.assertIn("unread_reason", columns(conn, "owner_messages"))

    def test_a_request_carries_its_resume_hash(self):
        conn = self.fresh_control()
        self.assertIn("resume_hash", columns(conn, "spool_requests"))


class UpgradeCopyTest(_Base):
    """A17: a migration runs on a copy; a failed one leaves the original."""

    def setUp(self):
        super().setUp()
        self.m1 = schema.Migration(1, "probe-one", (
            "CREATE TABLE schema_meta (key TEXT PRIMARY KEY NOT NULL, "
            "value TEXT NOT NULL)",
            "CREATE TABLE probe_one (id TEXT PRIMARY KEY NOT NULL)",
        ))
        self.m2 = schema.Migration(2, "probe-two", (
            "CREATE TABLE probe_two (id TEXT PRIMARY KEY NOT NULL)",
            "ALTER TABLE probe_one ADD COLUMN note TEXT",
        ))

    def make_v1(self, path=None):
        conn = schema.open_control(path or self.db, create=True,
                                   migrations=(self.m1,))
        conn.close()

    def test_a_migration_runs_on_a_copy_and_the_original_stays(self):
        self.make_v1()
        before = sha256(self.db)
        result = schema.upgrade_with_copy(self.db, migrations=(self.m1, self.m2))
        self.assertEqual(result.version_from, 1)
        self.assertEqual(result.version_to, 2)
        self.assertEqual(result.applied, ("probe-two",))
        self.assertNotEqual(result.new_path, result.old_path)
        self.assertEqual(sha256(self.db), before, "the original changed")
        self.assertEqual(schema.version_of(result.new_path), 2)

    def test_a_failed_migration_leaves_the_original_and_no_copy(self):
        self.make_v1()
        before = sha256(self.db)
        broken = schema.Migration(2, "broken", ("CREATE TABLE probe_two (id TEXT) "
                                               "THIS IS NOT SQL",))
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.upgrade_with_copy(self.db, migrations=(self.m1, broken))
        self.assertEqual(caught.exception.code, "migration_failed")
        self.assertEqual(sha256(self.db), before, "the original changed")
        leftovers = [p.name for p in self.db.parent.iterdir()
                     if ".upgrade-" in p.name]
        self.assertEqual(leftovers, [], "a failed copy was left behind")

    def test_a_migration_that_rebuilds_a_referenced_table_works(self):
        self.make_v1()
        conn = schema.open_control(self.db, migrations=(self.m1,))
        conn.execute("INSERT INTO probe_one VALUES('row')")
        conn.close()
        rebuild = schema.Migration(2, "rebuild", (
            "CREATE TABLE probe_one_new (id TEXT PRIMARY KEY NOT NULL, note TEXT)",
            "INSERT INTO probe_one_new(id) SELECT id FROM probe_one",
            "DROP TABLE probe_one",
            "ALTER TABLE probe_one_new RENAME TO probe_one",
        ))
        result = schema.upgrade_with_copy(self.db, migrations=(self.m1, rebuild))
        check = schema.open_control(result.new_path, migrations=(self.m1, rebuild))
        self.addCleanup(check.close)
        self.assertEqual(check.execute("SELECT id FROM probe_one").fetchone()[0],
                         "row")

    def test_an_up_to_date_file_needs_no_copy(self):
        self.make_v1()
        result = schema.upgrade_with_copy(self.db, migrations=(self.m1,))
        self.assertEqual(result.new_path, result.old_path)

    def test_a_state_root_with_a_space_upgrades(self):
        spaced = self.tmp / "with a space" / "control.db"
        self.make_v1(spaced)
        result = schema.upgrade_with_copy(spaced, migrations=(self.m1, self.m2))
        self.assertEqual(result.version_to, 2)

    def test_a_zero_byte_file_is_not_upgraded(self):
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"")
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.upgrade_with_copy(self.db)
        self.assertEqual(caught.exception.code, "store_unreadable")


class IncidentSourceTest(_Base):
    """Once control.db exists a missing JSON store may not read as 'no incidents'."""

    def test_a_new_store_is_unmigrated_and_refuses(self):
        conn = self.fresh_control()
        self.assertEqual(schema.incidents_source(conn), "unmigrated")
        with self.assertRaises(schema.IncidentsUnmigrated):
            schema.require_incidents_source(conn)

    def test_a_migrated_store_passes(self):
        conn = self.fresh_control()
        schema.set_incidents_source(conn, "control.db")
        self.assertEqual(schema.require_incidents_source(conn), "control.db")

    def test_an_unknown_source_value_refuses(self):
        conn = self.fresh_control()
        conn.execute("UPDATE schema_meta SET value='half-moved' WHERE key=?",
                     (schema.INCIDENTS_SOURCE_KEY,))
        with self.assertRaises(schema.IncidentsUnmigrated):
            schema.incidents_source(conn)

    def test_a_missing_marker_refuses(self):
        conn = self.fresh_control()
        conn.execute("DELETE FROM schema_meta WHERE key=?",
                     (schema.INCIDENTS_SOURCE_KEY,))
        with self.assertRaises(schema.IncidentsUnmigrated):
            schema.incidents_source(conn)

    def test_writing_an_unknown_source_is_refused(self):
        conn = self.fresh_control()
        with self.assertRaises(schema.IncidentsUnmigrated):
            schema.set_incidents_source(conn, "somewhere")


class DefinitionalUpdateTest(_Base):
    """A1: the close rules hold on UPDATE too, and the measurement is its own."""

    def add_ruling(self, conn, ruling_id="D"):
        conn.execute("INSERT INTO definitional_rulings(id, question, "
                     "owner_verbatim, condition_text, condition_state, "
                     "measurement_script_path, measurement_script_sha256, "
                     "measurement_script_commit, created_at) VALUES(?, 'q', "
                     "'the rule', 'when X lands', 'OPEN', 's.py', 'abc', 'c', 't')",
                     (ruling_id,))

    def add_measurement(self, conn, measurement_id="M", ruling_id="D",
                        discriminating=1):
        conn.execute("INSERT INTO measurements(id, definitional_id, attempt_no, "
                     "script_path, script_sha256, script_commit, run_by, "
                     "started_at, ended_at, discriminating) VALUES(?, ?, 1, "
                     "'s.py', 'abc', 'c', 'gov', 't', 't', ?)",
                     (measurement_id, ruling_id, discriminating))

    def close(self, conn, ruling_id="D", candidate="a", measurement="M"):
        conn.execute("UPDATE definitional_rulings SET condition_state='CLOSED', "
                     "chosen_candidate=?, measurement_id=?, closed_at='t', "
                     "condition_met_at='t', condition_evidence='the PR merged' "
                     "WHERE id=?", (candidate, measurement, ruling_id))

    def test_a_close_by_update_needs_a_real_candidate(self):
        conn = self.fresh_control()
        self.add_ruling(conn)
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C', 'D', 'a', 'A')")
        self.add_measurement(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.close(conn, candidate="ghost")

    def test_a_close_by_update_needs_a_discriminating_measurement(self):
        conn = self.fresh_control()
        self.add_ruling(conn)
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C', 'D', 'a', 'A')")
        self.add_measurement(conn, discriminating=0)
        with self.assertRaises(sqlite3.IntegrityError):
            self.close(conn)

    def test_the_measurement_must_belong_to_this_ruling(self):
        conn = self.fresh_control()
        self.add_ruling(conn)
        self.add_ruling(conn, ruling_id="E")
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C', 'D', 'a', 'A')")
        self.add_measurement(conn, measurement_id="M-E", ruling_id="E")
        with self.assertRaises(sqlite3.IntegrityError):
            self.close(conn)

    def test_a_close_by_update_without_a_measurement_is_refused(self):
        conn = self.fresh_control()
        self.add_ruling(conn)
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C', 'D', 'a', 'A')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE definitional_rulings SET condition_state='CLOSED',"
                         " chosen_candidate='a', closed_at='t', "
                         "condition_met_at='t', condition_evidence='e' WHERE id='D'")

    def test_the_full_legal_path_works(self):
        conn = self.fresh_control()
        self.add_ruling(conn)
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C', 'D', 'a', 'A')")
        self.add_measurement(conn)
        self.close(conn)
        row = conn.execute("SELECT condition_state, chosen_candidate FROM "
                           "definitional_rulings WHERE id='D'").fetchone()
        self.assertEqual(tuple(row), ("CLOSED", "a"))

    def test_a_closed_ruling_is_final(self):
        """Closing is the last write: the evidence and the measurement are set.

        The round-3 reading of A12 allowed a later evidence edit; a reviewer's
        matrix (n.py, "then edit evidence on closed row") refuses it, and F9
        names the measurement. The close statement carries the evidence.
        """
        conn = self.fresh_control()
        self.add_ruling(conn)
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C', 'D', 'a', 'A')")
        self.add_measurement(conn)
        self.close(conn)
        for statement in (
                "UPDATE definitional_rulings SET condition_evidence='more' "
                "WHERE id='D'",
                "UPDATE measurements SET discriminating=0 WHERE id='M'",
                "DELETE FROM definitional_rulings WHERE id='D'"):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)
        row = conn.execute("SELECT condition_state, condition_evidence FROM "
                           "definitional_rulings WHERE id='D'").fetchone()
        self.assertEqual(tuple(row), ("CLOSED", "the PR merged"))


class ReplaceTest(_Base):
    """A2: INSERT OR REPLACE and UPSERT cannot rewrite what must not change."""

    def replace(self, conn, table, values):
        keys = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        conn.execute(f"INSERT OR REPLACE INTO {table}({keys}) VALUES({marks})",
                     tuple(values.values()))

    def upsert(self, conn, table, values, key):
        keys = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        updates = ", ".join(f"{name}=excluded.{name}" for name in values
                            if name != key)
        conn.execute(f"INSERT INTO {table}({keys}) VALUES({marks}) "
                     f"ON CONFLICT({key}) DO UPDATE SET {updates}",
                     tuple(values.values()))

    def add_event(self, conn, event_id="E-1", seq=1, revision=1):
        conn.execute("INSERT INTO events(id, seq, at, kind, entity_type, "
                     "entity_id, revision_after) VALUES(?, ?, 't', 'note', "
                     "'ticket', 'T1', ?)", (event_id, seq, revision))

    def add_grant(self, conn, grant_id="G-1", consumed="2026-12-21T00:00:01"):
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at) VALUES(?, 'merge', 'active', 'C-1', "
                     "'owner_comment', 't')", (grant_id,))
        conn.execute("UPDATE grants SET consumed_at=?, consumed_event_id='EV' "
                     "WHERE id=?", (consumed, grant_id))

    def test_an_event_cannot_be_replaced_by_id(self):
        conn = self.fresh_control()
        self.add_event(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "events", {"id": "E-1", "seq": 9, "at": "forged",
                                          "kind": "note", "entity_type": "ticket",
                                          "entity_id": "T1"})
        with self.assertRaises(sqlite3.IntegrityError):
            self.upsert(conn, "events", {"id": "E-1", "seq": 9, "at": "forged",
                                         "kind": "note", "entity_type": "ticket",
                                         "entity_id": "T1"}, "id")

    def test_an_event_cannot_be_replaced_by_seq(self):
        conn = self.fresh_control()
        self.add_event(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "events", {"id": "E-2", "seq": 1, "at": "forged",
                                          "kind": "note", "entity_type": "ticket",
                                          "entity_id": "T2"})

    def test_an_event_cannot_be_replaced_by_its_cas_key(self):
        conn = self.fresh_control()
        self.add_event(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "events", {"id": "E-3", "seq": 3, "at": "forged",
                                          "kind": "note", "entity_type": "ticket",
                                          "entity_id": "T1",
                                          "revision_after": 1})

    def test_an_event_cannot_be_deleted_or_updated(self):
        conn = self.fresh_control()
        self.add_event(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM events WHERE id='E-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE events SET payload='x' WHERE id='E-1'")

    def test_a_consumed_grant_cannot_be_reset_by_replace(self):
        conn = self.fresh_control()
        self.add_grant(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "grants", {"id": "G-1", "scope": "merge",
                                          "state": "active", "source_id": "C-1",
                                          "source_kind": "owner_comment",
                                          "created_at": "t"})
        self.assertEqual(conn.execute("SELECT consumed_at FROM grants WHERE "
                                      "id='G-1'").fetchone()[0],
                         "2026-12-21T00:00:01")

    def test_a_passed_receipt_cannot_be_replaced(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        row = {"id": "R-1", "ticket_key": "PROJ-1", "acceptance_item": "a",
               "assignment_id": "A", "provider_kind": "session",
               "provider_id": "s", "origin": "governor", "input_hash": "i",
               "artifact_hash": "a", "tree_hash": "t", "observed_tree_hash": "t",
               "terminal_status": "passed", "verified_tree": "t",
               "usage_state": "unknown", "issued_by": "g", "issued_at": "t",
               "evidence_hash": "e"}
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO receipts({keys}) VALUES({marks})", tuple(row.values()))
        forged = dict(row, verification="forged")
        forged.pop("verification")
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "receipts", forged)

    def test_a_remote_write_result_cannot_be_replaced(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, state,"
                     " target, key_placement, body_hash, created_by, created_at) "
                     "VALUES('I', 'bvh:I', 'comment', 'WRITTEN', 't', 'b', 'h', "
                     "'g', 't')")
        conn.execute("INSERT INTO remote_write_results(intent_id, outcome) VALUES"
                     "('I', 'OUTCOME_UNKNOWN')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "remote_write_results", {"intent_id": "I",
                                                        "outcome": "LANDED"})

    def test_a_waiver_cannot_be_replaced(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, status)"
                     " VALUES('A-1', 'A', 'A-1', 'm', 'complete')")
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, status)"
                     " VALUES('A-2', 'A', 'A-2', 'm', 'complete')")
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, status)"
                     " VALUES('B-1', 'B', 'B-1', 'm', 'complete')")
        conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, "
                     "b_run, a_tree_sha, b_tree_sha, verdict, planted_checked, "
                     "compared_paths, created_at) VALUES('V', 's1', 'A-1', 'A-2', "
                     "'B-1', 'A-1', 'B-1', 'PASS', 1, '[]', 't')")
        conn.execute("INSERT INTO waivers(id, verdict_id, item, owner_source_id, "
                     "text, created_at) VALUES('W', 'V', 'row 17', 'C-1', 't', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "waivers", {"id": "W", "verdict_id": "V",
                                           "item": "changed",
                                           "owner_source_id": "C-1", "text": "x",
                                           "created_at": "t"})

    def test_an_anchor_cannot_be_replaced(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, state) "
                     "VALUES('AN', 't', 1, 'h', 'posted')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(conn, "anchors", {"id": "AN", "at": "t", "events_seq": 99,
                                           "chain_head": "forged", "state": "posted"})


class LoopFieldsTest(_Base):
    """A3: the loop tables carry what the three files persist, taken from them."""

    def loopctl(self):
        import importlib.util
        loop = ROOT / "harnesses" / "kimi-code" / "loop"
        spec_path = loop / "loop_spec.py"
        ctl_path = loop / "loopctl.py"
        for name, path in (("loop_spec_probe", spec_path), ("loopctl_probe", ctl_path)):
            if name in sys.modules:
                continue
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        return sys.modules["loop_spec_probe"], sys.modules["loopctl_probe"]

    def test_installed_json_keys_have_columns(self):
        loop_spec, loopctl = self.loopctl()
        state = self.tmp / "loop-state"
        workspace = self.tmp / "ws"
        workspace.mkdir()
        spec = loop_spec.LoopSpec(session_id="session-1", state_dir=str(state))
        loopctl.bind(spec, workspace=workspace, bound_at=1_000_000)
        installed = json.loads((state / "installed.json").read_text(encoding="utf-8"))
        conn = self.fresh_control()
        names = set(columns(conn, "loop_state"))
        missing = sorted(set(installed) - names)
        self.assertEqual(missing, [], f"installed.json keys without a column: "
                                      f"{missing}")
        # and one row built from it inserts
        row = {"loop_id": str(state), "spec_hash": installed["spec_sha256"],
               "session_id": installed["session_id"],
               "state": "bound", "updated_at": "t"}
        for key, value in installed.items():
            if key in names and key not in row and isinstance(value, (str, int)):
                row[key] = value
            elif key in names and key not in row and isinstance(value, (list, dict)):
                row[key] = json.dumps(value)
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO loop_state({keys}) VALUES({marks})",
                     tuple(row.values()))

    def test_job0_run_keys_have_columns(self):
        loop_spec, loopctl = self.loopctl()
        state = self.tmp / "loop-job0"
        workspace = self.tmp / "ws2"
        workspace.mkdir()
        spec = loop_spec.LoopSpec(session_id="session-2", state_dir=str(state))
        loopctl.bind(spec, workspace=workspace, bound_at=1_000_000)
        wire = ROOT / "harnesses" / "kimi-code" / "wirewatch" / "tests" / \
               "fixtures" / "wire"
        wires = sorted(wire.glob("*.jsonl"))[:1]
        result = loopctl.job0(state, wires=[str(p) for p in wires],
                              cwd_boundary=str(workspace))
        self.assertTrue((state / "job0" / "last_run.json").is_file(), result)
        run = json.loads((state / "job0" / "last_run.json").read_text(encoding="utf-8"))
        conn = self.fresh_control()
        names = set(columns(conn, "loop_state")) | set(columns(conn, "advancement_gate"))
        mapped = {"finished_at": "finished_at", "verdict": "job0_verdict",
                  "reason": "job0_reason", "stop_keys": "stop_keys",
                  "journal": "job0_journal", "summary_sha256": "job0_summary_sha256",
                  "wire_bytes": "job0_wire_bytes", "findings": "job0_findings",
                  "job0_max_age_ms": "job0_max_age_ms", "wires": None,
                  "stops": None, "session_id": "session_id"}
        for key in run:
            column = mapped.get(key, key)
            if column is None:
                continue
            self.assertIn(column, names, f"job0_run key {key} has no column")

    def test_a_repeated_clear_keeps_a_count(self):
        loop_spec, loopctl = self.loopctl()
        state = self.tmp / "loop-clear"
        workspace = self.tmp / "ws3"
        workspace.mkdir()
        spec = loop_spec.LoopSpec(session_id="session-3", state_dir=str(state))
        loopctl.bind(spec, workspace=workspace, bound_at=1_000_000)
        source = (ROOT / "harnesses" / "kimi-code" / "loop" / "loopctl.py"
                  ).read_text(encoding="utf-8")
        for name in ("clear_count", "cleared_at", "reason", "by", "key",
                     "kind"):
            self.assertIn(f'"{name}"', source,
                          f"loopctl's clear record has no {name}")
        conn = self.fresh_control()
        names = set(columns(conn, "loop_findings"))
        for key in ("kind", "key", "at", "cleared_at", "clear_count", "reason",
                    "cleared_by"):
            self.assertIn(key, names)
        conn.execute("INSERT INTO loop_state(loop_id, session_id, spec_hash, state,"
                     " updated_at) VALUES('L', 's', 'h', 'bound', 't')")
        conn.execute("INSERT INTO loop_findings(id, loop_id, kind, key, at, "
                     "cleared_at, clear_count, reason) VALUES('F1', 'L', 'cleared',"
                     " 'k1', 2, 2, 1, 'fixed')")
        conn.execute("INSERT INTO loop_findings(id, loop_id, kind, key, at, "
                     "cleared_at, clear_count, reason) VALUES('F2', 'L', 'cleared',"
                     " 'k1', 3, 3, 2, 'fixed again')")
        conn.execute("INSERT INTO loop_findings(id, loop_id, kind, key, toast) "
                     "VALUES('F3', 'L', 'toast', 'k1', 'shown')")

    def test_a_runner_journal_field_has_a_column(self):
        source = (ROOT / "harnesses" / "kimi-code" / "runner" / "runner.py").read_text(
            encoding="utf-8")
        conn = self.fresh_control()
        names = set(columns(conn, "journal_entries"))
        import re
        fields = set()
        for line in source.splitlines():
            if '"event": "' not in line:
                continue
            for name in re.findall(r'"([a-z_]+)":', line):
                if name != "event":
                    fields.add(name)
        self.assertTrue(fields)
        missing = sorted(name for name in fields if name not in names)
        self.assertEqual(missing, [], f"journal fields without a column: {missing}")

    def test_a_fractional_timeout_and_an_interrupted_turn_are_stored(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO journal_entries(id, source, journal_id, seq, at, "
                     "event, timeout_s, envelope_status) VALUES('J', 'runner', "
                     "'root', 0, 't', 'dispatch_open', 60.5, 'interrupted')")
        row = conn.execute("SELECT timeout_s, envelope_status FROM journal_entries"
                           ).fetchone()
        self.assertEqual(tuple(row), (60.5, "interrupted"))


class SpoolKeyTest(_Base):
    """B1: a request id is unique per session."""

    def test_the_same_request_id_fits_two_sessions(self):
        conn = self.fresh_control()
        for sid in ("a", "b"):
            conn.execute("INSERT INTO spool_requests(request_id, sid, verb, "
                         "register_revision, received_at, state) VALUES('same', ?, "
                         "'x', 1, 't', 'received')", (sid,))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO spool_requests(request_id, sid, verb, "
                         "register_revision, received_at, state) VALUES('same', "
                         "'a', 'x', 1, 't', 'received')")


class ManifestTest(_Base):
    """B4: an unknown pusher is recorded as unknown."""

    def test_a_null_pusher_is_recorded_as_unknown(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                     "scope_count, ruling_count, imported_at) VALUES('G', 'r', "
                     "'main', 's', NULL, 12, 3, 't')")
        self.assertEqual(conn.execute("SELECT pusher_recorded FROM g0_manifest"
                                      ).fetchone()[0], 0)

    def test_a_known_pusher_is_recorded_as_known(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                     "scope_count, ruling_count, imported_at) VALUES('G', 'r', "
                     "'main', 's', 'someone', 12, 3, 't')")
        self.assertEqual(conn.execute("SELECT pusher_recorded FROM g0_manifest"
                                      ).fetchone()[0], 1)

    def test_the_same_blob_is_registered_once(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                     "scope_count, ruling_count, imported_at) VALUES"
                     "('G-1', 'r', 'main', 's', 'u', 12, 3, 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                         "scope_count, ruling_count, imported_at) VALUES"
                         "('G-2', 'r', 'main', 's', 'u2', 12, 3, 't')")


class CompletenessTest(_Base):
    """Every requirement a wave-2 package names has its tables and columns."""

    def test_every_required_control_table_exists(self):
        conn = self.fresh_control()
        for requirement, tables in schema.REQUIRED_TABLES.items():
            with self.subTest(requirement=requirement):
                schema.require_tables(conn, tables)

    def test_every_required_trace_table_exists(self):
        conn = schema.open_trace(self.trace, create=True)
        self.addCleanup(conn.close)
        for requirement, tables in schema.TRACE_REQUIRED_TABLES.items():
            with self.subTest(requirement=requirement):
                schema.require_tables(conn, tables)

    def test_the_named_columns_are_present(self):
        conn = self.fresh_control()
        wanted = {
            "events": ("id", "seq", "revision_before", "revision_after",
                       "evidence_hash", "prev_hash", "chain_hash",
                       "register_revision"),
            "remote_write_intents": ("intent_id", "key", "key_placement", "state"),
            "remote_write_results": ("intent_id", "outcome", "read_back"),
            "receipts": ("assignment_id", "provider_kind", "provider_id",
                         "origin", "input_hash", "artifact_hash", "tree_hash",
                         "terminal_status", "verified_tree", "usage_state"),
            "leases": ("kind", "scope", "owner_id", "tmp_dir", "ends_at", "state",
                       "release_owner_id", "release_reason"),
            "lease_processes": ("pid", "created_at"),
            "owner_holds": ("scope", "reason", "source_id", "released_at",
                            "release_reason"),
            "hold_predicates": ("predicate_type", "ticket_key", "ticket_state",
                                "repo", "pr_number", "at_id", "ruling_id",
                                "due_at"),
            "definitional_rulings": ("owner_verbatim", "condition_state",
                                     "chosen_candidate", "measurement_id",
                                     "condition_met_at", "condition_evidence"),
            "measurements": ("script_sha256", "script_commit", "attempt_no",
                             "discriminating", "refused_reason"),
            "sessions": ("sid", "name", "host_instance_id", "host_session_id",
                         "agent_id", "parent_sid", "lease_id", "bootstrap_line",
                         "resume_issued_hash"),
            "usage": ("usage_state", "input_tokens", "credit_remaining"),
            "plans": ("ticket_key", "locator", "digest", "state"),
            "anchors": ("events_seq", "chain_head", "posted_readback", "state"),
            "loop_state": ("spec_hash", "state", "revision", "session_id"),
            "advancement_gate": ("stop_unresolved", "job0_stale",
                                 "last_decision_at"),
            "journal_entries": ("source", "journal_id", "seq", "event"),
            "ab_verdicts": ("a_run", "b_run", "verdict", "noise_floor",
                            "planted_checked", "a_tree_sha"),
            "waivers": ("verdict_id", "item", "owner_source_id", "transferable"),
            "incidents": ("lane", "target", "rules", "status", "close_record"),
            "g0_manifest": ("repo", "ref", "sha", "pusher"),
        }
        for table, names in wanted.items():
            with self.subTest(table=table):
                present = columns(conn, table)
                for name in names:
                    self.assertIn(name, present, f"{table}.{name} is missing")

    def test_the_trace_store_carries_the_owner_message_row(self):
        conn = schema.open_trace(self.trace, create=True)
        self.addCleanup(conn.close)
        names = columns(conn, "owner_messages")
        for name in ("message_id", "session_id", "at", "turn_position",
                     "text_hash", "prompt_id", "attribution", "unread_reason"):
            self.assertIn(name, names)

    def test_the_schema_summary_names_the_vocabulary(self):
        summary = schema.schema_summary()
        self.assertEqual(summary["control_version"], schema.CONTROL_VERSION)
        self.assertIn("mission", summary["vocabularies"])
        self.assertIn("lease", summary["transitions"])
        self.assertTrue(summary["control_tables"])

    def test_an_empty_file_is_never_mistaken_for_a_healthy_store(self):
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"")
        with self.assertRaises(schema.SchemaRefused):
            schema.open_control(self.db, create=True)


class GuardMatrixTest(_Base):
    """B1: every guarded row, on every unique key, by every verb, two ways.

    The keys come from the schema (`PRAGMA index_list` / `index_info`), not from
    a list typed here, so a table that grows a unique key without a guard fails
    this test. Each case runs once through the shipped open function (recursive
    triggers on, so REPLACE fires the DELETE trigger) and once through a bare
    `sqlite3.connect` (recursive triggers off, so only the INSERT guards can
    hold). The seeded rows must be unchanged after every refused attempt.
    """

    # What an UPDATE probe changes: a column the guarded rule speaks about. A
    # held lease and an open incident are editable in the ways their lifecycle
    # allows, so their probe names the one edit that is not.
    UPDATE_PROBE = {
        "events": {"payload": "x"},
        "grants": {"scope": "other"},
        "receipts": {"evidence_hash": "x"},
        "remote_write_intents": {"target": "other"},
        "remote_write_results": {"outcome": "NOT_FOUND"},
        "waivers": {"item": "other"},
        "anchors": {"chain_head": "forged"},
        "incidents": {"lane": "s1/b"},
        "definitional_rulings": {"question": "other"},
        "ab_verdicts": {"verdict": "FAIL"},
    }
    NO_DELETE_GUARD = ("ab_verdicts",)

    def keys_of(self, conn, table):
        keys = []
        for row in conn.execute("PRAGMA index_list(%r)" % table).fetchall():
            if not row[2]:
                continue
            columns = [info[2] for info in conn.execute(
                "PRAGMA index_info(%r)" % row[1]).fetchall()]
            keys.append((row[1], columns))
        return keys

    def pk_of(self, conn, table):
        return [row[1] for row in conn.execute(
            "PRAGMA table_info(%r)" % table).fetchall() if row[5]]

    def seed(self, conn, table):
        """One guarded row of `table`, with the neighbours it needs."""
        if table == "events":
            conn.execute("INSERT INTO events(id, seq, at, kind, entity_type, "
                         "entity_id) VALUES('E-1', 1, 't', 'note', 'ticket', "
                         "'T1')")
        elif table == "grants":
            conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                         "source_kind, created_at) VALUES('G-1', 'merge', "
                         "'active', 'C-1', 'owner_comment', 't')")
            conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:01', "
                         "consumed_event_id='EV' WHERE id='G-1'")
        elif table == "receipts":
            self.add_ticket(conn)
            conn.execute("INSERT INTO receipts(id, ticket_key, acceptance_item, "
                         "assignment_id, provider_kind, provider_id, origin, "
                         "input_hash, artifact_hash, tree_hash, "
                         "observed_tree_hash, terminal_status, verified_tree, "
                         "usage_state, issued_by, issued_at, evidence_hash) "
                         "VALUES('R-1', 'PROJ-1', 'a', 'A', 'session', 's', "
                         "'governor', 'i', 'a', 't', 't', 'passed', 't', "
                         "'unknown', 'g', 't', 'e')")
        elif table == "remote_write_intents":
            self.seed_intent(conn, "CONFIRMED")
        elif table == "remote_write_results":
            self.seed_intent(conn, "WRITTEN", intent_id="I-2")
            conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                         "VALUES('I-2', 'LANDED')")
            conn.execute("UPDATE remote_write_intents SET state='CONFIRMED' "
                         "WHERE intent_id='I-2'")
        elif table == "waivers":
            self.seed_verdict(conn)
            conn.execute("INSERT INTO waivers(id, verdict_id, item, "
                         "owner_source_id, text, created_at) VALUES('W-1', "
                         "'V-1', 'row 17', 'C-1', 't', 't')")
        elif table == "anchors":
            conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, "
                         "state) VALUES('AN-1', 't', 1, 'h', 'confirmed')")
        elif table == "leases":
            conn.execute("INSERT INTO leases(id, kind, scope, owner_id, "
                         "granted_at, ends_at, state) VALUES('L-1', 'suite', "
                         "'scope', 'A', 't', 't', 'held')")
        elif table == "incidents":
            conn.execute("INSERT INTO incidents(id, lane, target, rules, "
                         "status, opened_at) VALUES('N-1', 's1/a', 'x', '[]', "
                         "'open', 't')")
        elif table == "definitional_rulings":
            self.seed_closed_ruling(conn)
        elif table == "ab_verdicts":
            self.seed_verdict(conn)
        elif table == "ab_items":
            self.seed_verdict(conn)
            conn.execute("INSERT INTO ab_items(id, verdict_id, path, result) "
                         "VALUES('AI-1', 'V-1', 'a/path', 'same')")
        else:                                 # pragma: no cover - a new table
            raise AssertionError(f"no guarded row for {table}")

    def seed_intent(self, conn, state, intent_id="I-1"):
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, "
                     "state, target, key_placement, body_hash, created_by, "
                     "created_at) VALUES(?, ?, 'comment', ?, 't', 'b', 'h', 'g', "
                     "'t')", (intent_id, "bvh:" + intent_id, state))

    def seed_verdict(self, conn):
        if conn.execute("SELECT COUNT(*) FROM ab_verdicts").fetchone()[0]:
            return
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                     "status) VALUES('A-1', 'A', 'tA', 'm', 'complete')")
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                     "status) VALUES('A-2', 'A', 'tA2', 'm', 'complete')")
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                     "status) VALUES('B-1', 'B', 'tB', 'm', 'complete')")
        conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, "
                     "b_run, a_tree_sha, b_tree_sha, verdict, planted_checked, "
                     "compared_paths, created_at) VALUES('V-1', 's1', 'A-1', "
                     "'A-2', 'B-1', 'tA', 'tB', 'PASS', 1, '[]', 't')")

    def seed_closed_ruling(self, conn):
        conn.execute("INSERT INTO definitional_rulings(id, question, "
                     "owner_verbatim, condition_text, condition_state, "
                     "measurement_script_path, measurement_script_sha256, "
                     "measurement_script_commit, created_at) VALUES('D-1', 'q', "
                     "'v', 'when X lands', 'OPEN', 's.py', 'abc', 'c', 't')")
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C-1', 'D-1', 'a', 'A')")
        conn.execute("INSERT INTO measurements(id, definitional_id, attempt_no, "
                     "script_path, script_sha256, script_commit, run_by, "
                     "started_at, ended_at, discriminating) VALUES('M-1', "
                     "'D-1', 1, 's.py', 'abc', 'c', 'gov', 't', 't', 1)")
        conn.execute("UPDATE definitional_rulings SET condition_state='CLOSED', "
                     "chosen_candidate='a', measurement_id='M-1', closed_at='t', "
                     "condition_met_at='t', condition_evidence='e' WHERE "
                     "id='D-1'")

    def rows(self, conn, table):
        return [dict(row) for row in conn.execute("SELECT * FROM %s" % table)]

    def insert(self, conn, table, verb, values):
        columns = list(values)
        marks = ", ".join("?" for _ in columns)
        prefix = "INSERT OR REPLACE" if verb == "REPLACE" else "INSERT"
        sql = (f"{prefix} INTO {table}({', '.join(columns)}) "
               f"VALUES({marks})")
        if verb == "UPSERT":
            keys = self.pk_of(conn, table)
            updates = ", ".join("%s=excluded.%s" % (name, name)
                                for name in columns if name not in keys)
            sql += " ON CONFLICT(%s) DO UPDATE SET %s" % (
                ", ".join(keys), updates or "%s=excluded.%s"
                % (columns[0], columns[0]))
        conn.execute(sql, tuple(values.values()))

    def assertRefused(self, conn, table, verb, values, probe=None):
        with self.assertRaises(sqlite3.IntegrityError):
            if verb == "UPDATE":
                sets = ", ".join("%s=?" % name for name in probe)
                conn.execute("UPDATE %s SET %s" % (table, sets),
                             tuple(probe.values()))
            elif verb == "DELETE":
                keys = self.pk_of(conn, table)
                where = " AND ".join("%s=?" % name for name in keys)
                conn.execute("DELETE FROM %s WHERE %s" % (table, where),
                             tuple(values[name] for name in keys))
            else:
                self.insert(conn, table, verb, values)

    def probes_for(self, conn, table, row):
        """One row per unique key of `table` that conflicts on that key alone.

        A probe for the primary key is the seeded row itself; a probe for any
        other key keeps that key's columns and moves the primary key, so the
        insert conflicts on that one key and nowhere else.
        """
        pk = self.pk_of(conn, table)
        out = []
        seen = set()
        for key_name, columns in self.keys_of(conn, table):
            if any(column is None for column in columns):
                continue                      # an expression index
            values = dict(row)
            if sorted(columns) != sorted(pk):
                for name in pk:
                    values[name] = ("%s-2" % row[name]
                                    if isinstance(row[name], str)
                                    else row[name] + 1)
            fingerprint = tuple(sorted(values.items()))
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            out.append((key_name, values, sorted(columns) == sorted(pk)))
        return out

    def test_every_guarded_row_is_protected_on_every_key_and_verb(self):
        base = self.fresh_control()
        for table in sorted(schema.GUARDS):
            self.seed(base, table)
        seeded = {table: self.rows(base, table) for table in sorted(schema.GUARDS)}
        for table in sorted(schema.GUARDS):
            every_key = self.keys_of(base, table)
            keys = [key for key in every_key
                    if not any(column is None for column in key[1])]
            with self.subTest(table=table):
                self.assertTrue(keys, f"{table} has no unique key")
                guards = [name for name in trigger_names(base)
                          if name.startswith(table + "_guard_ins")]
                generated = [name for name in guards
                             if name.startswith(table + "_guard_ins_")]
                self.assertEqual(len(generated), len(keys),
                                 f"{table}: {len(keys)} unique key(s) but "
                                 f"{len(generated)} INSERT guard(s); a new key "
                                 "needs a guard")
                if len(every_key) > len(keys):
                    others = [name for name in trigger_names(base)
                              if name.startswith(table + "_")
                              and not name.startswith(table + "_guard_")]
                    self.assertTrue(
                        others, f"{table}: an expression key has no guard of "
                        "its own")
            row = seeded[table][0]
            for key_name, values, is_pk in self.probes_for(base, table, row):
                for verb in ("INSERT", "REPLACE", "UPSERT"):
                    with self.subTest(table=table, key=key_name, verb=verb):
                        self.assertRefused(base, table, verb, values)
                        self.assertEqual(self.rows(base, table), seeded[table])
                if not is_pk or table not in self.UPDATE_PROBE:
                    continue
                with self.subTest(table=table, key=key_name, verb="UPDATE"):
                    self.assertRefused(base, table, "UPDATE", values,
                                       probe=self.UPDATE_PROBE[table])
                    self.assertEqual(self.rows(base, table), seeded[table])
                if table not in self.NO_DELETE_GUARD:
                    with self.subTest(table=table, key=key_name, verb="DELETE"):
                        self.assertRefused(base, table, "DELETE", values)
                        self.assertEqual(self.rows(base, table), seeded[table])

    def test_a_bare_connection_cannot_replace_a_guarded_row(self):
        """recursive_triggers is a per-connection pragma; the guards are not."""
        base = self.fresh_control()
        for table in sorted(schema.GUARDS):
            self.seed(base, table)
        seeded = {table: self.rows(base, table) for table in sorted(schema.GUARDS)}
        for table in sorted(schema.GUARDS):
            row = seeded[table][0]
            for key_name, values, _is_pk in self.probes_for(base, table, row):
                for verb in ("INSERT", "REPLACE", "UPSERT"):
                    conn = sqlite3.connect(str(self.db), isolation_level=None)
                    conn.row_factory = sqlite3.Row
                    try:
                        with self.subTest(table=table, key=key_name, verb=verb):
                            self.assertRefused(conn, table, verb, values)
                            self.assertEqual(self.rows(conn, table),
                                             seeded[table])
                    finally:
                        conn.close()


class GuardedLegalPathTest(_Base):
    """B1: the legal paths the guards must keep working."""

    def add_ticket(self, conn, key="PROJ-1"):
        super().add_ticket(conn, key=key)

    def receipt(self, conn, receipt_id, status):
        conn.execute("INSERT INTO receipts(id, ticket_key, acceptance_item, "
                     "assignment_id, provider_kind, provider_id, origin, "
                     "input_hash, artifact_hash, tree_hash, observed_tree_hash, "
                     "terminal_status, verified_tree, usage_state, issued_by, "
                     "issued_at, evidence_hash) VALUES(?, 'PROJ-1', 'a', 'A', "
                     "'session', 's', 'governor', 'i', 'a', 't', 't', ?, 't', "
                     "'unknown', 'g', 't', 'e')", (receipt_id, status))

    def test_an_aborted_receipt_then_a_failed_one_then_a_passed_one(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        self.receipt(conn, "R-1", "aborted")
        conn.execute("UPDATE receipts SET terminal_status='failed' WHERE id='R-1'")
        conn.execute("UPDATE receipts SET terminal_status='passed' WHERE id='R-1'")
        row = conn.execute("SELECT terminal_status FROM receipts").fetchone()
        self.assertEqual(row[0], "passed")

    def test_a_result_goes_unknown_then_landed_then_the_intent_is_confirmed(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, "
                     "state, target, key_placement, body_hash, created_by, "
                     "created_at) VALUES('I-1', 'bvh:1', 'comment', 'WRITTEN', "
                     "'t', 'b', 'h', 'g', 't')")
        conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                     "VALUES('I-1', 'OUTCOME_UNKNOWN')")
        conn.execute("UPDATE remote_write_results SET outcome='LANDED', "
                     "remote_id='9', confirmed_at='t' WHERE intent_id='I-1'")
        conn.execute("UPDATE remote_write_intents SET state='CONFIRMED' "
                     "WHERE intent_id='I-1'")
        row = conn.execute("SELECT state FROM remote_write_intents").fetchone()
        self.assertEqual(row[0], "CONFIRMED")

    def test_a_grant_expires_and_a_grant_is_revoked(self):
        conn = self.fresh_control()
        for grant_id, end in (("G-1", "expired"), ("G-2", "revoked")):
            conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                         "source_kind, created_at) VALUES(?, 'merge', 'active', "
                         "?, 'owner_comment', 't')", (grant_id, "C-" + grant_id))
        conn.execute("UPDATE grants SET state='expired' WHERE id='G-1'")
        conn.execute("UPDATE grants SET state='revoked', revoked_at='t' "
                     "WHERE id='G-2'")
        states = [row[0] for row in conn.execute(
            "SELECT state FROM grants ORDER BY id")]
        self.assertEqual(states, ["expired", "revoked"])

    def test_an_outcome_unknown_grant_is_resolved_and_then_consumed(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at) VALUES('G-1', 'merge', "
                     "'OUTCOME_UNKNOWN', 'C-1', 'owner_comment', 't')")
        conn.execute("UPDATE grants SET state='active' WHERE id='G-1'")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00', action_id='a' "
                     "WHERE id='G-1'")
        row = conn.execute("SELECT state, consumed_at FROM grants").fetchone()
        self.assertEqual(tuple(row), ("active", "2026-12-21T00:00:00"))

    def test_a_pending_anchor_is_confirmed(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, state) "
                     "VALUES('AN-1', 't', 1, 'h', 'posted')")
        conn.execute("UPDATE anchors SET state='confirmed', confirmed_at='t', "
                     "posted_readback='h' WHERE id='AN-1'")
        row = conn.execute("SELECT state FROM anchors").fetchone()
        self.assertEqual(row[0], "confirmed")

    def test_a_measurement_crashes_is_retried_and_the_ruling_closes(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO definitional_rulings(id, question, "
                     "owner_verbatim, condition_text, condition_state, created_at)"
                     " VALUES('D-1', 'q', 'v', 'w', 'OPEN', 't')")
        conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                     "candidate_key, label) VALUES('C-1', 'D-1', 'a', 'A')")
        for attempt in (1, 2):
            conn.execute("INSERT INTO measurements(id, definitional_id, "
                         "attempt_no, script_path, script_sha256, script_commit, "
                         "run_by, started_at) VALUES(?, 'D-1', ?, 's.py', 'abc', "
                         "'c', 'gov', 't')", ("M-%d" % attempt, attempt))
        conn.execute("UPDATE measurements SET discriminating=1, ended_at='t' "
                     "WHERE id='M-2'")
        conn.execute("UPDATE definitional_rulings SET condition_state='CLOSED', "
                     "chosen_candidate='a', measurement_id='M-2', closed_at='t', "
                     "condition_met_at='t', condition_evidence='e' WHERE id='D-1'")
        row = conn.execute("SELECT condition_state FROM definitional_rulings"
                           ).fetchone()
        self.assertEqual(row[0], "CLOSED")


class LoopColumnTypeTest(_Base):
    """F7: the loop columns carry the types loopctl writes."""

    def test_the_version_is_an_integer(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO loop_state(loop_id, session_id, version, "
                     "spec_hash, state, updated_at) VALUES('L', 's', 3, 'h', "
                     "'bound', 't')")
        row = conn.execute("SELECT version, typeof(version) FROM loop_state"
                           ).fetchone()
        self.assertEqual(tuple(row), (3, "integer"))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE loop_state SET version='three'")

    def test_job0_wires_and_stops_have_columns(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO loop_state(loop_id, session_id, spec_hash, "
                     "job0_wires, job0_stops, state, updated_at) VALUES('L', "
                     "'s', 'h', '[1, 2]', 1, 'bound', 't')")
        row = conn.execute("SELECT job0_wires, job0_stops FROM loop_state"
                           ).fetchone()
        self.assertEqual(tuple(row), ("[1, 2]", 1))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE loop_state SET job0_stops='one'")


class GrantRevivalTest(_Base):
    """F8: a grant is consumed once, only while it is live."""

    def grant(self, conn, grant_id, **kwargs):
        values = {"id": grant_id, "scope": "merge", "state": "active",
                  "source_id": "C-" + grant_id, "source_kind": "owner_comment",
                  "created_at": "t"}
        values.update(kwargs)
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        conn.execute(f"INSERT INTO grants({columns}) VALUES({marks})",
                     tuple(values.values()))

    def test_a_row_cannot_be_inserted_already_consumed(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.grant(conn, "G-1", consumed_at="2026-12-21T00:00:00")

    def test_an_expired_grant_cannot_be_consumed(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1")
        conn.execute("UPDATE grants SET state='expired' WHERE id='G-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-1'")

    def test_a_grant_past_its_expiry_cannot_be_consumed(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1", expires_at="2000-01-01T00:00:00")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET consumed_at='2026-01-01T00:00:00' "
                         "WHERE id='G-1'")

    def test_a_revoked_or_expired_grant_cannot_go_back_to_active(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1")
        self.grant(conn, "G-2")
        conn.execute("UPDATE grants SET state='revoked' WHERE id='G-1'")
        conn.execute("UPDATE grants SET state='expired' WHERE id='G-2'")
        for grant_id in ("G-1", "G-2"):
            with self.subTest(grant=grant_id):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE grants SET state='active' WHERE id=?",
                                 (grant_id,))

    def test_a_consumed_grant_may_still_be_revoked(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-1'")
        conn.execute("UPDATE grants SET state='revoked', revoked_at='t' "
                     "WHERE id='G-1'")
        self.assertEqual(conn.execute("SELECT state FROM grants").fetchone()[0],
                         "revoked")


class JournalCheckTest(_Base):
    """F9: each journal CHECK guards its own column, in the right order."""

    def entry(self, conn, **kwargs):
        values = {"id": "J", "source": "runner", "journal_id": "root",
                  "seq": 0, "at": "t", "event": "dispatch_open"}
        values.update(kwargs)
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        conn.execute(f"INSERT INTO journal_entries({columns}) VALUES({marks})",
                     tuple(values.values()))

    def test_the_checks_are_bound_to_their_own_columns(self):
        conn = self.fresh_control()
        for kwargs in ({"heartbeats": "many"}, {"payload_seq": "x"},
                       {"envelope_status": "junk"}, {"runner_pid": "x"},
                       {"payload_heartbeat_status": "junk"}):
            with self.subTest(**kwargs):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.entry(conn, **kwargs)

    def test_the_numbers_are_stored_as_numbers(self):
        conn = self.fresh_control()
        self.entry(conn, heartbeats=4, payload_seq=2, runner_pid=99,
                   envelope_status="interrupted",
                   payload_heartbeat_status="ok", exit_code=1)
        row = conn.execute("SELECT heartbeats, payload_seq, runner_pid, "
                           "envelope_status, exit_code FROM journal_entries"
                           ).fetchone()
        self.assertEqual(tuple(row), (4, 2, 99, "interrupted", 1))


class AbRepeatTest(_Base):
    """F9: the repeated A is a second run, not the A run itself."""

    def test_a_pass_refuses_the_same_run_as_its_repeat(self):
        conn = self.fresh_control()
        for run_id, arm in (("A-1", "A"), ("B-1", "B")):
            conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                         "status) VALUES(?, ?, ?, 'm', 'complete')",
                         (run_id, arm, "t" + arm))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, "
                         "a_repeat_run, b_run, a_tree_sha, b_tree_sha, verdict, "
                         "planted_checked, compared_paths, created_at) VALUES("
                         "'V', 's1', 'A-1', 'A-1', 'B-1', 'tA', 'tB', 'PASS', 1, "
                         "'[]', 't')")

    def test_an_ab_item_cannot_be_updated_or_deleted(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                     "status) VALUES('A-1', 'A', 'tA', 'm', 'complete')")
        conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, a_tree_sha, "
                     "verdict, compared_paths, created_at) VALUES('V', 's1', "
                     "'A-1', 'tA', 'NOT_MEASURED', '[]', 't')")
        conn.execute("INSERT INTO ab_items(id, verdict_id, path, result) "
                     "VALUES('I-1', 'V', 'a/path', 'same')")
        for statement in (
                "UPDATE ab_items SET result='changed' WHERE id='I-1'",
                "DELETE FROM ab_items WHERE id='I-1'",
                "INSERT INTO ab_items(id, verdict_id, path, result) "
                "VALUES('I-2', 'V', 'a/path', 'changed')",
                "INSERT OR REPLACE INTO ab_items(id, verdict_id, path, result) "
                "VALUES('I-2', 'V', 'a/path', 'changed')"):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError) as caught:
                    conn.execute(statement)
                self.assertIn("ab_item_final", str(caught.exception))

    def test_a_verdict_s_attempt_number_cannot_change(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                     "status) VALUES('A-1', 'A', 'tA', 'm', 'complete')")
        conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, a_tree_sha, "
                     "verdict, compared_paths, created_at) VALUES('V', 's1', "
                     "'A-1', 'tA', 'NOT_MEASURED', '[]', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE ab_verdicts SET attempt_no=2 WHERE id='V'")

    def test_a_written_verdict_cannot_change(self):
        conn = self.fresh_control()
        for run_id, arm in (("A-1", "A"), ("A-2", "A"), ("B-1", "B")):
            conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                         "status) VALUES(?, ?, ?, 'm', 'complete')",
                         (run_id, arm, "t" + arm))
        conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, a_tree_sha, "
                     "verdict, compared_paths, created_at) VALUES('V', 's1', "
                     "'A-1', 'tA', 'NOT_MEASURED', '[]', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE ab_verdicts SET verdict='PASS', b_run='B-1', "
                         "b_tree_sha='tB', a_repeat_run='A-2', "
                         "planted_checked=1 WHERE id='V'")


class UpdateOrReplaceTest(_Base):
    """Item 5: `UPDATE OR REPLACE` cannot evict a guarded row on a bare connection.

    On the shipped connection the REPLACE's implicit DELETE fires the DELETE
    trigger. A bare `sqlite3.connect` has recursive triggers off, so the guard
    that has to hold there is a BEFORE UPDATE one: an UPDATE whose new key lands
    on a guarded row is refused whatever the conflict clause says.
    """

    def seed(self, conn):
        """Two rows per guarded table: one guarded, one that is not."""
        conn.execute("INSERT INTO tickets(key, title, state, opened_at, "
                     "updated_at) VALUES('PROJ-1', 't', 'CODING', 't', 't')")
        # receipts: a passed one, and a failed one that would steal its tree
        for receipt_id, tree, status in (("R-1", "t", "passed"),
                                         ("R-2", "x", "failed")):
            conn.execute(
                "INSERT INTO receipts(id, ticket_key, acceptance_item, "
                "assignment_id, provider_kind, provider_id, origin, input_hash, "
                "artifact_hash, tree_hash, observed_tree_hash, terminal_status, "
                "verified_tree, usage_state, issued_by, issued_at, "
                "evidence_hash) VALUES(?, 'PROJ-1', 'a', 'A', 'session', 's', "
                "'governor', 'i', 'a', ?, ?, ?, ?, 'unknown', 'g', 't', 'e')",
                (receipt_id, tree, tree, status, tree))
        # grants: a consumed one on (merge, C-1), and a live one elsewhere
        for grant_id, scope, source, state, consumed in (
                ("G-1", "merge", "C-1", "active", True),
                ("G-2", "other", "C-2", "active", False)):
            conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                         "source_kind, created_at) VALUES(?, ?, ?, ?, "
                         "'owner_comment', 't')", (grant_id, scope, state, source))
            if consumed:
                conn.execute("UPDATE grants SET consumed_at=? WHERE id=?",
                             ("2026-12-21T00:00:01", grant_id))
        # incidents: one open, one closed
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('N-1', 's1/a', 'x', '[]', 'open', 't')")
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('N-2', 's1/b', 'y', '[]', 'open', 't')")
        conn.execute("UPDATE incidents SET status='closed', closed_at='t', "
                     "close_record='r', close_source_id='C' WHERE id='N-2'")
        # leases: one held, one released on another scope
        conn.execute("INSERT INTO leases(id, kind, scope, owner_id, granted_at, "
                     "ends_at, state) VALUES('L-1', 'suite', 'scope', 'A', 't', "
                     "'t', 'held')")
        conn.execute("INSERT INTO leases(id, kind, scope, owner_id, granted_at, "
                     "ends_at, state, released_at, release_owner_id) VALUES("
                     "'L-2', 'worktree', 'other', 'B', 't', 't', 'released', "
                     "'t', 'B')")
        # anchors: one confirmed, one posted
        conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, state) "
                     "VALUES('AN-1', 't', 1, 'h', 'confirmed')")
        conn.execute("INSERT INTO anchors(id, at, events_seq, chain_head, state) "
                     "VALUES('AN-2', 't', 2, 'h', 'posted')")
        # remote writes: one confirmed, one intended
        for intent_id, state in (("I-1", "CONFIRMED"), ("I-2", "INTENDED")):
            conn.execute(
                "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
                "target, key_placement, body_hash, created_by, created_at) "
                "VALUES(?, ?, 'comment', ?, 't', 'b', 'h', 'g', 't')",
                (intent_id, "bvh:" + intent_id, state))
        # a closed ruling and an open one
        for ruling_id in ("D-1", "D-2"):
            conn.execute(
                "INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                "condition_state, created_at) VALUES(?, 'q', 'v', 'OPEN', 't')",
                (ruling_id,))
            conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                         "candidate_key, label) VALUES(?, ?, 'a', 'A')",
                         ("C-" + ruling_id, ruling_id))
        conn.execute("INSERT INTO measurements(id, definitional_id, attempt_no, "
                     "script_path, script_sha256, script_commit, run_by, "
                     "started_at, ended_at, discriminating) VALUES('M-1', 'D-1', "
                     "1, 's.py', 'a', 'c', 'g', 't', 't', 1)")
        conn.execute("UPDATE definitional_rulings SET condition_state='CLOSED', "
                     "chosen_candidate='a', measurement_id='M-1', closed_at='t' "
                     "WHERE id='D-1'")

    # (table, SET clause, WHERE) — the second row is moved onto the guarded one's
    # key, which is exactly what UPDATE OR REPLACE deletes.
    STEALS = (
        ("receipts", "tree_hash='t', observed_tree_hash='t', verified_tree='t', "
         "terminal_status='passed'", "id='R-2'"),
        ("grants", "scope='merge', source_id='C-1'", "id='G-2'"),
        ("incidents", "lane='s1/a', target='x'", "id='N-2'"),
        ("leases", "scope='scope', kind='suite', state='held'", "id='L-2'"),
        ("anchors", "id='AN-1'", "id='AN-2'"),
        ("remote_write_intents", "key='bvh:I-1'", "intent_id='I-2'"),
        ("definitional_rulings", "id='D-1'", "id='D-2'"),
    )

    def test_update_or_replace_is_refused_on_a_bare_connection(self):
        base = self.fresh_control()
        self.seed(base)
        before = {table: [dict(row) for row in base.execute(
            "SELECT * FROM %s" % table)] for table, _set, _where in self.STEALS}
        for table, set_clause, where in self.STEALS:
            with self.subTest(table=table):
                conn = sqlite3.connect(str(self.db), isolation_level=None)
                conn.row_factory = sqlite3.Row
                try:
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute("UPDATE OR REPLACE %s SET %s WHERE %s"
                                     % (table, set_clause, where))
                    self.assertEqual(
                        [dict(row) for row in conn.execute(
                            "SELECT * FROM %s" % table)], before[table])
                finally:
                    conn.close()

    def test_update_or_replace_is_refused_on_the_shipped_connection(self):
        conn = self.fresh_control()
        self.seed(conn)
        for table, set_clause, where in self.STEALS:
            with self.subTest(table=table):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE OR REPLACE %s SET %s WHERE %s"
                                 % (table, set_clause, where))

    def test_a_closed_incident_cannot_be_edited_or_deleted(self):
        conn = self.fresh_control()
        self.seed(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE incidents SET rules='[\"edited\"]' "
                         "WHERE id='N-2'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM incidents WHERE id='N-2'")

    def test_a_verdict_cannot_be_edited_or_deleted(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, "
                     "status) VALUES('A-1', 'A', 'tA', 'm', 'complete')")
        conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, a_tree_sha, "
                     "verdict, compared_paths, created_at) VALUES('V', 's1', "
                     "'A-1', 'tA', 'NOT_MEASURED', '[]', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE ab_verdicts SET compared_paths='[\"x\"]' "
                         "WHERE id='V'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM ab_verdicts WHERE id='V'")

    def test_a_closed_ruling_s_candidates_are_final(self):
        conn = self.fresh_control()
        self.seed(conn)
        for statement in (
                "INSERT INTO ruling_candidates(id, definitional_id, "
                "candidate_key, label) VALUES('C-9', 'D-1', 'b', 'B')",
                "INSERT OR REPLACE INTO ruling_candidates(id, definitional_id, "
                "candidate_key, label) VALUES('C-D-1', 'D-1', 'b', 'B')",
                "UPDATE ruling_candidates SET label='B' WHERE id='C-D-1'",
                "DELETE FROM ruling_candidates WHERE id='C-D-1'"):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)
        label = conn.execute("SELECT label FROM ruling_candidates "
                             "WHERE id='C-D-1'").fetchone()[0]
        self.assertEqual(label, "A")
        # an open ruling's candidates still move
        conn.execute("UPDATE ruling_candidates SET label='B' WHERE id='C-D-2'")

    def test_a_revoked_grant_cannot_go_to_pending(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at) VALUES('G-1', 'merge', 'revoked', "
                     "'C-1', 'owner_comment', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET state='pending' WHERE id='G-1'")

    def test_a_second_grant_from_a_consumed_source_is_refused(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at) VALUES('G-1', 'merge', 'active', "
                     "'C-1', 'owner_comment', 't')")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-1'")
        conn.execute("UPDATE grants SET state='revoked', revoked_at='t' "
                     "WHERE id='G-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                         "source_kind, created_at) VALUES('G-2', 'merge', "
                         "'active', 'C-1', 'owner_comment', 't')")

    def test_expires_at_has_one_utc_spelling(self):
        conn = self.fresh_control()
        for value in ("2020-01-01T00:00:00Z", "2020-01-01", "2020-01-01T00:00",
                      "2020-01-01 00:00:00", "2020-13-01T00:00:00"):
            with self.subTest(value=value):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("INSERT INTO grants(id, scope, state, "
                                 "source_id, source_kind, created_at, expires_at)"
                                 " VALUES(?, 'merge', 'active', ?, "
                                 "'owner_comment', 't', ?)",
                                 ("G-" + value, "C-" + value, value))
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at, expires_at) VALUES('G-OK', "
                     "'merge', 'active', 'C-OK', 'owner_comment', 't', "
                     "'2026-12-21T00:00:00')")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM grants WHERE "
                                      "id='G-OK'").fetchone()[0], 1)


class TransitionTableTest(_Base):
    """Item 4: a kind with a closed list and no table refuses typed, not raw."""

    def test_an_incident_has_no_transition_table(self):
        with self.assertRaises(schema.StateRefused) as caught:
            schema.check_transition("incident", "open", "closed")
        self.assertEqual(caught.exception.code, "no_transition_table")
        self.assertFalse(schema.transition_allowed("incident", "open", "closed"))

    def test_a_word_that_is_not_a_vocabulary_is_still_a_programming_error(self):
        with self.assertRaises(KeyError):
            schema.check_transition("widget", "a", "b")

    def test_every_kind_with_a_table_still_answers(self):
        for kind in schema.TRANSITION_KINDS:
            state = schema.VOCABULARIES[kind][0]
            self.assertIsNone(schema.check_transition(kind, state, state))


class SignatureCacheTest(_Base):
    """Item 6: the cache key includes the statements' content, not their count."""

    def test_two_migrations_of_one_statement_have_two_signatures(self):
        one = (schema.Migration(1, "initial",
                                ("CREATE TABLE alpha (x TEXT)",)),)
        two = (schema.Migration(1, "initial",
                                ("CREATE TABLE beta (x TEXT)",)),)
        self.assertIn(("table", "alpha"), schema.expected_signature(one))
        self.assertIn(("table", "beta"), schema.expected_signature(two))
        self.assertNotIn(("table", "beta"), schema.expected_signature(one))

    def test_a_statement_edited_in_place_is_a_new_signature(self):
        before = (schema.Migration(1, "initial",
                                   ("CREATE TABLE gamma (x TEXT NOT NULL)",)),)
        after = (schema.Migration(1, "initial",
                                  ("CREATE TABLE gamma (x TEXT)",)),)
        self.assertIn("not null", schema.expected_signature(before)[
            ("table", "gamma")])
        self.assertNotIn("not null", schema.expected_signature(after)[
            ("table", "gamma")])


class GrantStateTableTest(_Base):
    """S2: one approval, one use — the state table holds on every pair."""

    def grant(self, conn, grant_id, state, scope="merge", source="C-1",
              consumed_at=None):
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at, consumed_at) VALUES(?, ?, ?, ?, "
                     "'owner_comment', 't', ?)",
                     (grant_id, scope, state, source, consumed_at))

    def move(self, conn, grant_id, to_state):
        conn.execute("UPDATE grants SET state=? WHERE id=?", (to_state, grant_id))

    def test_every_pair_of_states_follows_the_table(self):
        conn = self.fresh_control()
        counter = 0
        for from_state in schema.GRANT_STATES:
            for to_state in schema.GRANT_STATES:
                counter += 1
                grant_id = "G-%d" % counter
                with self.subTest(**{"from": from_state, "to": to_state}):
                    self.grant(conn, grant_id, from_state, source=grant_id)
                    allowed = (to_state == from_state
                               or to_state in schema.GRANT_TRANSITIONS[from_state])
                    if allowed:
                        self.move(conn, grant_id, to_state)
                        self.assertEqual(conn.execute(
                            "SELECT state FROM grants WHERE id=?",
                            (grant_id,)).fetchone()[0], to_state)
                    else:
                        with self.assertRaises(sqlite3.IntegrityError):
                            self.move(conn, grant_id, to_state)
                        self.assertEqual(conn.execute(
                            "SELECT state FROM grants WHERE id=?",
                            (grant_id,)).fetchone()[0], from_state)

    def test_outcome_unknown_is_entered_only_from_active(self):
        conn = self.fresh_control()
        for state in ("pending", "revoked", "expired"):
            grant_id = "G-" + state
            with self.subTest(**{"from": state}):
                self.grant(conn, grant_id, state, source=grant_id)
                with self.assertRaises(sqlite3.IntegrityError):
                    self.move(conn, grant_id, "OUTCOME_UNKNOWN")
        self.grant(conn, "G-active", "active", source="S-active")
        self.move(conn, "G-active", "OUTCOME_UNKNOWN")
        self.move(conn, "G-active", "active")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-active'")

    def test_a_revoked_grant_has_no_route_to_usable(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1", "active", source="S-1")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-1'")
        self.move(conn, "G-1", "revoked")
        for to_state in ("pending", "active", "OUTCOME_UNKNOWN"):
            with self.subTest(to=to_state):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.move(conn, "G-1", to_state)

    def test_a_pending_sibling_cannot_be_activated_after_a_consumption(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1", "active", scope="merge", source="S-1")
        self.grant(conn, "G-2", "pending", scope="merge", source="S-1")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-1'")
        conn.execute("UPDATE grants SET state='revoked' WHERE id='G-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.move(conn, "G-2", "active")

    def test_a_live_grant_cannot_be_moved_onto_a_consumed_source(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1", "active", scope="merge", source="S-1")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE id='G-1'")
        self.grant(conn, "G-2", "active", scope="merge", source="S-2")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET source_id='S-1' WHERE id='G-2'")
        self.grant(conn, "G-3", "pending", scope="other", source="S-1")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE grants SET scope='merge' WHERE id='G-3'")

    def test_a_second_grant_of_a_consumed_pair_cannot_be_inserted_at_all(self):
        conn = self.fresh_control()
        self.grant(conn, "G-1", "active", scope="merge", source="S-1")
        conn.execute("UPDATE grants SET consumed_at='2026-12-21T00:00:00' WHERE "
                     "id='G-1'")
        for state in ("pending", "active", "OUTCOME_UNKNOWN", "expired",
                      "revoked"):
            with self.subTest(state=state):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.grant(conn, "G-" + state, state, scope="merge",
                               source="S-1")


class ClosedTargetTest(_Base):
    """S3: a closed incident, candidate and measurement are not overwritable."""

    def seed(self, conn):
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('N-1', 's1/a', 'x', '[]', 'open', 't')")
        conn.execute("UPDATE incidents SET status='closed', closed_at='t', "
                     "close_record='r', close_source_id='C' WHERE id='N-1'")
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('N-2', 's1/b', 'y', '[]', 'open', 't')")
        for ruling_id in ("D-1", "D-2"):
            conn.execute("INSERT INTO definitional_rulings(id, question, "
                         "owner_verbatim, condition_state, created_at) "
                         "VALUES(?, 'q', 'v', 'OPEN', 't')", (ruling_id,))
            conn.execute("INSERT INTO ruling_candidates(id, definitional_id, "
                         "candidate_key, label) VALUES(?, ?, 'a', 'A')",
                         ("K-" + ruling_id, ruling_id))
            conn.execute("INSERT INTO measurements(id, definitional_id, "
                         "attempt_no, script_path, script_sha256, script_commit, "
                         "run_by, started_at, discriminating) VALUES(?, ?, 1, "
                         "'p', 'h', 'c', 'g', 't', 1)",
                         ("M-" + ruling_id, ruling_id))
        conn.execute("UPDATE definitional_rulings SET condition_state='CLOSED', "
                     "chosen_candidate='a', measurement_id='M-D-1', closed_at='t'"
                     " WHERE id='D-1'")

    STEALS = (
        ("incidents", "id='N-2'", "id='N-1'"),
        ("ruling_candidates", "id='K-D-2'", "id='K-D-1'"),
        ("measurements", "id='M-D-2'", "id='M-D-1'"),
    )

    def test_update_or_replace_cannot_overwrite_a_closed_row_on_a_bare_connection(self):
        base = self.fresh_control()
        self.seed(base)
        for table, set_clause, where in self.STEALS:
            with self.subTest(table=table):
                conn = sqlite3.connect(str(self.db), isolation_level=None)
                conn.row_factory = sqlite3.Row
                try:
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute("UPDATE OR REPLACE %s SET %s WHERE %s"
                                     % (table, set_clause, where))
                finally:
                    conn.close()

    def test_a_candidate_or_measurement_cannot_move_into_a_closed_ruling(self):
        conn = self.fresh_control()
        self.seed(conn)
        for statement in (
                "UPDATE ruling_candidates SET definitional_id='D-1', "
                "candidate_key='b' WHERE id='K-D-2'",
                "UPDATE measurements SET definitional_id='D-1', attempt_no=2 "
                "WHERE id='M-D-2'"):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)

    def test_a_closed_row_cannot_be_replaced_from_an_open_ruling(self):
        conn = self.fresh_control()
        self.seed(conn)
        for statement in (
                "INSERT OR REPLACE INTO ruling_candidates(id, definitional_id, "
                "candidate_key, label) VALUES('K-D-1', 'D-2', 'b', 'B')",
                "INSERT OR REPLACE INTO measurements(id, definitional_id, "
                "attempt_no, script_path, script_sha256, script_commit, run_by, "
                "started_at) VALUES('M-D-1', 'D-2', 9, 'p', 'h', 'c', 'g', 't')"):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)


class UtcAndCodeTest(_Base):
    """S5: `consumed_at` is UTC too, a calendar-invalid date refuses, and the
    delete of a closed incident says so with its own code."""

    def test_consumed_at_has_the_same_utc_rule(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at) VALUES('G-1', 'merge', 'active', "
                     "'C-1', 'owner_comment', 't')")
        for value in ("2026-12-22T07:00:00Z", "2026-12-22", "2026-12-22T07:00",
                      "2026-12-22 07:00:00", "2026-02-31T00:00:00"):
            with self.subTest(value=value):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE grants SET consumed_at=? WHERE id='G-1'",
                                 (value,))
        conn.execute("UPDATE grants SET consumed_at='2026-12-22T07:00:00' "
                     "WHERE id='G-1'")
        self.assertEqual(conn.execute("SELECT consumed_at FROM grants WHERE "
                                      "id='G-1'").fetchone()[0],
                         "2026-12-22T07:00:00")

    def test_a_calendar_invalid_expiry_refuses(self):
        conn = self.fresh_control()
        for value in ("2026-02-31T00:00:00", "2026-04-31T00:00:00",
                      "2026-02-29T00:00:00", "2024-02-29T00:00:00"):
            with self.subTest(value=value):
                if value == "2024-02-29T00:00:00":
                    conn.execute("INSERT INTO grants(id, scope, state, "
                                 "source_id, source_kind, created_at, expires_at)"
                                 " VALUES('G-ok', 'merge', 'active', 'C-ok', "
                                 "'owner_comment', 't', ?)", (value,))
                    continue
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("INSERT INTO grants(id, scope, state, "
                                 "source_id, source_kind, created_at, "
                                 "expires_at) VALUES(?, 'merge', 'active', ?, "
                                 "'owner_comment', 't', ?)",
                                 ("G-" + value, "C-" + value, value))

    def test_deleting_a_closed_incident_reports_its_own_code(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('N-1', 's1/a', 'x', '[]', 'open', 't')")
        conn.execute("UPDATE incidents SET status='closed', closed_at='t', "
                     "close_record='r', close_source_id='C' WHERE id='N-1'")
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            conn.execute("DELETE FROM incidents WHERE id='N-1'")
        self.assertIn("incident_closed", str(caught.exception))
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('N-2', 's1/b', 'y', '[]', 'open', 't')")
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            conn.execute("DELETE FROM incidents WHERE id='N-2'")
        self.assertIn("incident_open", str(caught.exception))


class RebuildRecipeTest(_Base):
    """S4: the documented rebuild works for every guarded table.

    Two forms were tried. The **copy-first** one (the recipe in
    `docs/steps/S2.md`) needs no pragma: copy into `<t>_seed`, drop `<t>`,
    re-create `<t>` from its stored DDL, copy back, drop the seed, then re-run the
    table's indexes and triggers. The **rename** one
    (`ALTER TABLE <t>_seed RENAME TO <t>`, with `legacy_alter_table`) works on
    the SQLite here and is reported broken on another version, so the test
    records it and does not rely on it. Both run on a store that holds a row and
    its child rows, and the comparison is object by object against a fresh store.
    """

    def seeder(self):
        return GuardMatrixTest(
            "test_every_guarded_row_is_protected_on_every_key_and_verb")

    def columns_of(self, conn, table):
        """The *writable* columns: a generated column cannot be inserted into."""
        return [row[1] for row in conn.execute(
            "PRAGMA table_xinfo(%r)" % table).fetchall() if row[6] == 0]

    def copy_first(self, table, columns):
        objects = schema.objects_naming(table)
        ddl = objects[0]
        seed_ddl = ddl.replace("CREATE TABLE %s (" % table,
                               "CREATE TABLE %s_seed (" % table, 1)
        names = ", ".join(columns)
        return (
            seed_ddl,
            "INSERT INTO %s_seed(%s) SELECT %s FROM %s" % (table, names, names,
                                                           table),
            "DROP TABLE %s" % table,
            ddl,
            "INSERT INTO %s(%s) SELECT %s FROM %s_seed" % (table, names, names,
                                                           table),
            "DROP TABLE %s_seed" % table,
        ) + objects[1:]

    def rename(self, table, columns):
        objects = schema.objects_naming(table)
        ddl = objects[0]
        seed_ddl = ddl.replace("CREATE TABLE %s (" % table,
                               "CREATE TABLE %s_seed (" % table, 1)
        names = ", ".join(columns)
        return (
            "PRAGMA legacy_alter_table=ON",
            seed_ddl,
            "INSERT INTO %s_seed(%s) SELECT %s FROM %s" % (table, names, names,
                                                           table),
            "DROP TABLE %s" % table,
            "ALTER TABLE %s_seed RENAME TO %s" % (table, table),
            "PRAGMA legacy_alter_table=OFF",
        ) + objects[1:]

    def objects_of(self, table):
        return {_object_name(statement)
                for statement in schema.objects_naming(table)}

    def children_of(self, conn, table):
        """The tables whose foreign keys point at `table`."""
        out = set()
        for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"):
            for row in conn.execute("PRAGMA foreign_key_list(%r)" % name):
                if row[2] == table and name != table:
                    out.add(name)
        return sorted(out)

    def child_rows(self, conn, table):
        """One valid child row for the tables this test seeds a child into.

        A table with a referencing row is listed here by name; every other
        referencing table is counted and expected to stay empty, so a child row
        that silently failed to insert cannot pass as "nothing to keep".
        """
        key = [row[1] for row in conn.execute(
            "PRAGMA table_info(%r)" % table).fetchall() if row[5]][0]
        parent = conn.execute("SELECT %s FROM %s LIMIT 1" % (key, table)
                              ).fetchone()[0]
        rows = []
        if table == "ab_verdicts":
            rows.append(("ab_items", {"id": "child-ab-item",
                                      "verdict_id": parent,
                                      "path": "the/path", "result": "same"}))
        if table == "leases":
            rows.append(("lease_processes", {"lease_id": parent, "pid": 1,
                                             "created_at": "1"}))
        return rows

    def store_with_rows(self, table):
        """A store holding one row of `table` and a child row where one exists."""
        directory = self.tmp / ("rebuild-" + table)
        directory.mkdir(parents=True, exist_ok=True)
        base = directory / "control.db"
        conn = schema.open_control(base, create=True)
        if table == "g0_manifest":
            conn.execute(
                "INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                "scope_count, ruling_count, imported_at) VALUES('g0', 'r', "
                "'refs/heads/main', 'a' * 40, 'me', 1, 1, 't')")
        else:
            self.seeder().seed(conn, table)
        for child, values in self.child_rows(conn, table):
            marks = ", ".join("?" for _ in values)
            # a child row that does not insert is a broken fixture, not a
            # skipped row: the count below would then prove nothing
            conn.execute("INSERT INTO %s(%s) VALUES(%s)"
                         % (child, ", ".join(values), marks),
                         tuple(values.values()))
        fresh = schema.schema_signature(conn)
        columns = self.columns_of(conn, table)
        counts = {table: conn.execute("SELECT COUNT(*) FROM %s" % table
                                      ).fetchone()[0]}
        for child in self.children_of(conn, table):
            counts[child] = conn.execute("SELECT COUNT(*) FROM %s" % child
                                         ).fetchone()[0]
        conn.close()
        return base, fresh, columns, counts

    def build(self, base, table, statements):
        migration = schema.Migration(2, "rebuild " + table, tuple(statements))
        migrations = schema.CONTROL_MIGRATIONS + (migration,)
        result = schema.upgrade_with_copy(base, migrations=migrations)
        return schema.open_control(result.new_path, migrations=migrations)

    EXTRA = ("g0_manifest",)   # no guard, but a generated column
    # A table whose columns a later migration **added** has no single CREATE
    # that carries them all, so this recipe (build `<t>_seed` from the one DDL,
    # copy out, drop, recreate, copy back) cannot rebuild it. Its rebuild is
    # `upgrade_with_copy`'s, and FieldWriteMigrationTest holds that both ways.
    EXTENDED = ("remote_write_intents",)

    def test_the_recipe_rebuilds_every_guarded_table(self):
        for table in sorted(schema.GUARDS) + list(self.EXTRA):
            if table in self.EXTENDED:
                continue
            with self.subTest(table=table):
                base, fresh, columns, counts = self.store_with_rows(table)
                rebuilt = self.build(base, table,
                                     self.copy_first(table, columns))
                try:
                    signature = schema.schema_signature(rebuilt)
                    owned = self.objects_of(table)
                    for key, sql in fresh.items():
                        if key[1] in owned:
                            self.assertEqual(signature.get(key), sql,
                                             f"{table}: {key} differs")
                    extra = sorted(key for key in signature
                                   if key[1] in owned and key not in fresh)
                    self.assertEqual(extra, [], f"{table}: extra objects")
                    for name, count in counts.items():
                        self.assertEqual(
                            rebuilt.execute("SELECT COUNT(*) FROM %s" % name
                                            ).fetchone()[0], count,
                            f"{table}: {name} lost rows")
                finally:
                    rebuilt.close()

    def test_the_rename_variant_is_recorded_and_not_relied_on(self):
        """Either renames correctly or refuses to build; never half a table."""
        outcomes = {}
        for table in sorted(schema.GUARDS) + list(self.EXTRA):
            if table in self.EXTENDED:
                continue
            with self.subTest(table=table):
                base, _fresh, columns, _counts = self.store_with_rows(table)
                try:
                    rebuilt = self.build(base, table,
                                         self.rename(table, columns))
                except schema.SchemaRefused as exc:
                    outcomes[table] = "refused:" + exc.code
                    continue
                try:
                    signature = schema.schema_signature(rebuilt)
                    reference = self.build(base, table,
                                           self.copy_first(table, columns))
                    try:
                        outcomes[table] = (
                            "same" if signature == schema.schema_signature(
                                reference) else "different")
                    finally:
                        reference.close()
                finally:
                    rebuilt.close()
        # every guarded table was run, and the recipe does not depend on this
        # form: the copy-first one is the one tested above and in the document
        self.assertEqual(sorted(outcomes),
                         sorted([name for name in
                                 list(schema.GUARDS) + list(self.EXTRA)
                                 if name not in self.EXTENDED]))
        for table, outcome in outcomes.items():
            self.assertTrue(outcome == "same" or outcome.startswith("refused:"),
                            f"{table}: the rename form left a half table "
                            f"({outcome})")

    def test_a_store_without_its_triggers_does_not_open(self):
        conn = schema.open_control(self.db, create=True)
        conn.execute("DROP TRIGGER grants_state_table")
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "schema_incomplete")


def _object_name(statement):
    """The name a CREATE statement gives its object."""
    head = statement.split("(", 1)[0].split()
    if "INDEX" in head:
        return statement.split()[head.index("INDEX") + 1]
    if "TRIGGER" in head:
        return statement.split()[head.index("TRIGGER") + 1]
    return statement.split()[head.index("TABLE") + 1] if "TABLE" in head else ""


class PartialIndexGuardTest(_Base):
    """Item 1 (regression against 58b5506): a partial index admits only rows its
    WHERE admits, so a row that leaves the index cannot collide with it."""

    def test_a_pending_sibling_of_a_consumed_grant_can_be_revoked_or_expired(self):
        """The sibling is parked *before* the consumption (after it, the insert
        is refused outright), and must still be closable afterwards."""
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at, expires_at) VALUES('G-1', 'm', "
                     "'active', 'S', 'owner_comment', 't', '2026-12-21T00:00:00')")
        for grant_id in ("G-revoked", "G-expired"):
            conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                         "source_kind, created_at) VALUES(?, 'm', 'pending', "
                         "'S', 'owner_comment', 't')", (grant_id,))
        conn.execute("UPDATE grants SET consumed_at='2026-12-20T00:00:00' "
                     "WHERE id='G-1'")
        for state, grant_id in (("revoked", "G-revoked"),
                                ("expired", "G-expired")):
            with self.subTest(state=state):
                conn.execute("UPDATE grants SET state=? WHERE id=?",
                             (state, grant_id))
                self.assertEqual(conn.execute(
                    "SELECT state FROM grants WHERE id=?",
                    (grant_id,)).fetchone()[0], state)

    def test_a_sweep_is_not_aborted_by_one_consumed_row(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at, expires_at) VALUES('G-1', 'm', "
                     "'active', 'S', 'owner_comment', 't', "
                     "'2026-12-20T00:00:00')")
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at, expires_at) VALUES('G-2', 'm', "
                     "'pending', 'S', 'owner_comment', 't', "
                     "'2026-12-20T00:00:00')")
        conn.execute("UPDATE grants SET consumed_at='2026-12-20T00:00:00' "
                     "WHERE id='G-1'")
        changed = conn.execute(
            "UPDATE grants SET state='expired' WHERE state='pending' "
            "AND expires_at < '2026-12-21T00:00:00'").rowcount
        self.assertEqual(changed, 1)

    def test_a_failed_receipt_can_be_marked_beside_a_passed_one(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        for receipt_id, status in (("R-1", "passed"), ("R-2", "failed")):
            conn.execute(
                "INSERT INTO receipts(id, ticket_key, acceptance_item, "
                "assignment_id, provider_kind, provider_id, origin, input_hash, "
                "artifact_hash, tree_hash, observed_tree_hash, terminal_status, "
                "verified_tree, usage_state, issued_by, issued_at, "
                "evidence_hash) VALUES(?, 'PROJ-1', 'a', 'A', 'session', 's', "
                "'governor', 'i', 'a', 't', 't', ?, 't', 'unknown', 'g', 't', "
                "'e')", (receipt_id, status))
        conn.execute("UPDATE receipts SET evidence_hash='e2' WHERE id='R-2'")
        conn.execute("UPDATE receipts SET terminal_status='aborted' WHERE id='R-2'")
        self.assertEqual(conn.execute("SELECT terminal_status FROM receipts "
                                      "WHERE id='R-2'").fetchone()[0], "aborted")

    def test_a_closed_incident_can_be_recorded_beside_an_open_one(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('N-1', 's1/a', 'x', '[]', 'open', 't')")
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at, closed_at, close_record, close_source_id) "
                     "VALUES('N-2', 's1/a', 'x', '[]', 'closed', 't', 't', 'r', "
                     "'C')")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM incidents WHERE lane='s1/a' AND target='x'"
        ).fetchone()[0], 2)

    def test_every_use_or_revoke_release_is_still_refused(self):
        """PR #151's one-use rules still hold after the NEW-side fix."""
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at) VALUES('G-1', 'm', 'active', 'S', "
                     "'owner_comment', 't')")
        conn.execute("UPDATE grants SET consumed_at='2026-12-20T00:00:00' "
                     "WHERE id='G-1'")
        conn.execute("UPDATE grants SET state='revoked' WHERE id='G-1'")
        for statement in (
                "INSERT INTO grants(id, scope, state, source_id, source_kind, "
                "created_at) VALUES('G-2', 'm', 'pending', 'S', "
                "'owner_comment', 't')",
                "UPDATE grants SET state='active' WHERE id='G-1'",
                "UPDATE grants SET consumed_at='2026-12-21T00:00:00' "
                "WHERE id='G-1'"):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)

    def test_the_state_table_holds_on_a_bare_connection_too(self):
        base = self.fresh_control()
        base.close()
        conn = sqlite3.connect(str(self.db), isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            counter = 0
            for from_state in schema.GRANT_STATES:
                for to_state in schema.GRANT_STATES:
                    counter += 1
                    grant_id = "B-%d" % counter
                    conn.execute(
                        "INSERT INTO grants(id, scope, state, source_id, "
                        "source_kind, created_at) VALUES(?, ?, ?, ?, "
                        "'owner_comment', 't')",
                        (grant_id, grant_id, from_state, grant_id))
                    allowed = (to_state == from_state
                               or to_state in schema.GRANT_TRANSITIONS[from_state])
                    with self.subTest(**{"from": from_state, "to": to_state}):
                        if allowed:
                            conn.execute("UPDATE grants SET state=? WHERE id=?",
                                         (to_state, grant_id))
                        else:
                            with self.assertRaises(sqlite3.IntegrityError):
                                conn.execute(
                                    "UPDATE grants SET state=? WHERE id=?",
                                    (to_state, grant_id))
        finally:
            conn.close()


class FieldWriteMigrationTest(_Base):
    """CONTROL_VERSION 3: `field_write` is a kind, and a v2 store migrates or is refused.

    The intent table's `kind` column carries a closed CHECK, so the kind list can
    only be widened by rebuilding the table. A store of the version before is
    migrated by `upgrade_with_copy` — every row kept, the original byte-identical
    — or refused as `upgrade_required`; it is never read as one of this version.
    """

    def v2_store(self):
        """A control.db of the version before, with the intent table it had then.

        The table is built from today's DDL with the new kind taken out of the
        CHECK, because that is exactly what a store written before this change
        holds; the fixture's own refusal of a `field_write` row is asserted, so a
        "v2" store that already knew the kind cannot pass as old.
        """
        self.tmp.mkdir(parents=True, exist_ok=True)
        path = self.tmp / "v2.db"
        old_ddl = schema._remote_write_intents_ddl().replace(
            ", 'field_write'", "")
        conn = sqlite3.connect(str(path), isolation_level=None)
        try:
            for migration in schema.CONTROL_MIGRATIONS[:2]:
                for statement in migration.statements:
                    if statement == schema._remote_write_intents_ddl():
                        statement = old_ddl
                    conn.execute(statement)
            conn.execute("INSERT INTO schema_meta(key, value) "
                         "VALUES('schema_version', '2') "
                         "ON CONFLICT(key) DO UPDATE SET value='2'")
            conn.execute(
                "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
                "target, key_placement, body_hash, created_by, created_at) "
                "VALUES('I-OLD', 'bvh:kept', 'comment', 'INTENDED', 'a ticket', "
                "'comment:last-line', 'h', 'me', '2026-12-24T00:00:00')")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO remote_write_intents(intent_id, key, kind, "
                    "state, target, key_placement, body_hash, created_by, "
                    "created_at) VALUES('I-NO', 'bvh:no', 'field_write', "
                    "'INTENDED', 'a ticket', 'comment:last-line', 'h', 'me', "
                    "'2026-12-24T00:00:00')")
        finally:
            conn.close()
        return path

    def test_a_store_of_the_version_before_is_upgraded_by_copy(self):
        old = self.v2_store()
        before = sha256(old)
        result = schema.upgrade_with_copy(old)
        self.assertEqual((result.version_from, result.version_to),
                         (2, schema.CONTROL_VERSION))
        self.assertEqual(sha256(old), before, "the original store changed")
        conn = schema.open_control(Path(result.new_path))
        try:
            rows = conn.execute("SELECT intent_id, kind FROM "
                                "remote_write_intents").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("I-OLD", "comment")],
                             "a row was lost in the rebuild")
            conn.execute(
                "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
                "target, key_placement, body_hash, created_by, created_at) "
                "VALUES('I-NEW', 'bvh:new', 'field_write', 'INTENDED', "
                "'PROJ-1', 'comment:last-line', 'h', 'me', "
                "'2026-12-24T00:00:00')")
        finally:
            conn.close()

    def test_a_store_of_the_version_before_is_refused_not_read_as_this_one(self):
        old = self.v2_store()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(old)
        self.assertEqual(caught.exception.code, "upgrade_required")
        self.assertIn("upgrade_with_copy", caught.exception.detail)

    def test_the_new_kind_is_in_the_vocabulary_and_an_unknown_one_is_refused(self):
        self.assertIn("field_write", schema.REMOTE_WRITE_KINDS)
        conn = self.fresh_control()
        conn.execute(
            "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
            "target, key_placement, body_hash, created_by, created_at) "
            "VALUES('I-1', 'bvh:one', 'field_write', 'INTENDED', 'PROJ-1', "
            "'comment:last-line', 'h', 'me', '2026-12-24T00:00:00')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
                "target, key_placement, body_hash, created_by, created_at) "
                "VALUES('I-2', 'bvh:two', 'field_wrote', 'INTENDED', 'PROJ-1', "
                "'comment:last-line', 'h', 'me', '2026-12-24T00:00:00')")


if __name__ == "__main__":
    unittest.main()
