#!/usr/bin/env python3
"""control.db / trace.db: versioned, fail-closed, and roomy enough for wave 2.

What this suite pins, in the order the plan puts it:

  * a store of another version, of an unknown shape, or unreadable **refuses**
    (LED-1 R11) — none of them opens as an empty database;
  * a schema change runs on a copy and a failed one leaves the original
    byte-identical (LED-1 R24);
  * a duplicate event id and a second event claiming one resulting revision are
    refused by the store itself (LED-1 R6, R046-R047);
  * usage is stored UNKNOWN, never 0 (GOV-5, R076);
  * every table and column a wave-2 package needs exists, and the closed shapes
    (typed predicates, one result row per intent, one active grant, one held
    lease per scope, a non-transferable waiver) are enforced by the schema.

Every database here is created under a temporary directory.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import state_schema as schema  # noqa: E402


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def index_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    return {row[0] for row in rows}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-schema-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.trace = self.tmp / "sessions" / "sid" / "trace.db"

    def open(self, path=None, **kwargs):
        conn = schema.open_control(path or self.db, **kwargs)
        self.addCleanup(conn.close)
        return conn

    def fresh_control(self):
        return self.open()


class VersionTest(_Base):
    def test_a_new_store_is_created_at_the_code_version(self):
        conn = self.fresh_control()
        self.assertEqual(schema.version_of(self.db), schema.CONTROL_VERSION)
        row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'"
                           ).fetchone()
        self.assertEqual(int(row[0]), schema.CONTROL_VERSION)

    def test_a_trace_store_is_created_with_its_own_migrations(self):
        conn = schema.open_trace(self.trace)
        self.addCleanup(conn.close)
        self.assertEqual(schema.version_of(self.trace), schema.TRACE_VERSION)
        schema.require_tables(conn, schema.TRACE_REQUIRED_TABLES["led-6"])
        self.assertIn("owner_messages", schema.table_names(conn))

    def test_a_newer_file_refuses_to_open(self):
        """R11: a governor of another version refuses to start and pages."""
        schema.open_control(self.db).close()
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'",
                     (str(schema.CONTROL_VERSION + 1),))
        conn.commit()
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "schema_newer")

    def test_an_older_file_refuses_and_names_the_copy_rule(self):
        schema.open_control(self.db).close()
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE schema_meta SET value='0' WHERE key='schema_version'")
        conn.commit()
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "upgrade_required")
        self.assertIn("upgrade_with_copy", caught.exception.detail)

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

    def test_a_missing_store_refuses_when_creation_is_off(self):
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db, create=False)
        self.assertEqual(caught.exception.code, "store_missing")

    def test_a_store_missing_a_required_table_refuses_by_name(self):
        conn = self.fresh_control()
        conn.execute("DROP TABLE receipts")
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.require_tables(conn, schema.REQUIRED_TABLES["led-3"])
        self.assertEqual(caught.exception.code, "schema_incomplete")
        self.assertIn("receipts", caught.exception.detail)

    def test_a_store_missing_a_table_refuses_on_open(self):
        """A dropped table is a wrong shape, not an empty store."""
        conn = self.fresh_control()
        conn.execute("DROP TABLE receipts")
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_control(self.db)
        self.assertEqual(caught.exception.code, "schema_incomplete")
        self.assertIn("receipts", caught.exception.detail)

    def test_a_trace_store_missing_a_table_refuses_on_open(self):
        conn = schema.open_trace(self.trace)
        conn.execute("DROP TABLE owner_messages")
        conn.close()
        with self.assertRaises(schema.SchemaRefused) as caught:
            schema.open_trace(self.trace)
        self.assertEqual(caught.exception.code, "schema_incomplete")

    def test_a_healthy_store_passes_its_integrity_check(self):
        conn = self.fresh_control()
        self.assertTrue(schema.verify(conn))

    def test_pragmas_are_the_ones_the_storage_contract_names(self):
        conn = self.fresh_control()
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 2)
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)


class UpgradeCopyTest(_Base):
    def setUp(self):
        super().setUp()
        self.m1 = schema.Migration(1, "probe-one", (
            "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
            "CREATE TABLE probe_one (id TEXT PRIMARY KEY)",
        ))
        self.m2 = schema.Migration(2, "probe-two", (
            "CREATE TABLE probe_two (id TEXT PRIMARY KEY)",
            "ALTER TABLE probe_one ADD COLUMN note TEXT",
        ))

    def make_v1(self):
        conn = schema.open_control(self.db, migrations=(self.m1,))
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
        self.assertIn("note", columns(schema.open_control(
            result.new_path, migrations=(self.m1, self.m2)), "probe_one"))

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

    def test_an_up_to_date_file_needs_no_copy(self):
        self.make_v1()
        result = schema.upgrade_with_copy(self.db, migrations=(self.m1,))
        self.assertEqual(result.new_path, result.old_path)
        self.assertEqual(result.applied, ())

    def test_migrations_apply_in_version_order(self):
        conn = schema.open_control(self.db, migrations=(self.m2, self.m1))
        self.addCleanup(conn.close)
        self.assertEqual(schema.version_of(self.db), 2)

    def test_a_state_root_with_a_space_in_its_path_upgrades(self):
        spaced = self.tmp / "with a space" / "control.db"
        conn = schema.open_control(spaced, migrations=(self.m1,))
        conn.close()
        result = schema.upgrade_with_copy(spaced, migrations=(self.m1, self.m2))
        self.assertEqual(result.version_to, 2)
        self.assertEqual(schema.version_of(result.new_path), 2)

    def test_a_migration_list_with_no_version_zero_is_still_ordered(self):
        three = schema.Migration(3, "probe-three", (
            "CREATE TABLE probe_three (id TEXT PRIMARY KEY)",))
        self.make_v1()
        result = schema.upgrade_with_copy(self.db, migrations=(self.m1, self.m2, three))
        self.assertEqual(result.applied, ("probe-two", "probe-three"))


class EventCasTest(_Base):
    """LED-1: a unique event id, and one event per resulting revision."""

    def insert(self, conn, event_id, revision_after, entity_id="T1"):
        conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "revision_after) VALUES(?, ?, ?, 'state', 'ticket', ?, ?)",
            (event_id, conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events"
                                    ).fetchone()[0], "2026-12-21T00:00:00",
             entity_id, revision_after))

    def test_a_duplicate_event_id_is_refused(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, "EV-1", 2)

    def test_a_second_event_claiming_one_revision_is_refused(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, "EV-2", 1)

    def test_the_next_revision_is_an_ordinary_insert(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", 1)
        self.insert(conn, "EV-2", 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_an_event_that_claims_no_revision_is_not_cas_guarded(self):
        conn = self.fresh_control()
        self.insert(conn, "EV-1", None)
        self.insert(conn, "EV-2", None)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_the_cas_index_exists(self):
        conn = self.fresh_control()
        self.assertIn("events_cas", index_names(conn))


class UsageTest(_Base):
    """GOV-5: UNKNOWN is a state, never a zero."""

    def insert(self, conn, **values):
        row = {"id": "U-1", "scope": "turn", "usage_state": "unknown"}
        row.update(values)
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO usage({keys}) VALUES({marks})", tuple(row.values()))

    def test_unknown_is_stored_as_null_and_reads_back_as_null(self):
        conn = self.fresh_control()
        self.insert(conn)
        stored = conn.execute("SELECT input_tokens, output_tokens, credit_remaining "
                              "FROM usage").fetchone()
        self.assertEqual(tuple(stored), (None, None, None))

    def test_unknown_cannot_carry_a_zero(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, input_tokens=0)

    def test_reported_needs_a_number_and_a_time(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, usage_state="reported", reported_at="2026-12-21T00:00:00")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, usage_state="reported", input_tokens=10)

    def test_reported_takes_a_zero_when_it_is_a_report(self):
        conn = self.fresh_control()
        self.insert(conn, usage_state="reported", input_tokens=0, output_tokens=0,
                    reported_at="2026-12-21T00:00:00")

    def test_a_state_outside_the_list_is_refused(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(conn, usage_state="maybe")


class LeaseConstraintTest(_Base):
    """STO-2: one holder per scope; the process identity is pid plus creation."""

    def acquire(self, conn, lease_id="L-1", kind="suite", scope="suite", state="held"):
        conn.execute(
            "INSERT INTO leases(id, kind, scope, owner_id, granted_at, ends_at, state) "
            "VALUES(?, ?, ?, 'run-1', '2026-12-21T00:00:00', '2026-12-21T02:00:00', ?)",
            (lease_id, kind, scope, state))

    def test_one_run_holds_a_scope_at_a_time(self):
        conn = self.fresh_control()
        self.acquire(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.acquire(conn, lease_id="L-2")

    def test_after_release_the_next_run_takes_it(self):
        conn = self.fresh_control()
        self.acquire(conn)
        conn.execute("UPDATE leases SET state='released' WHERE id='L-1'")
        self.acquire(conn, lease_id="L-2")

    def test_a_process_is_recorded_with_its_creation_time(self):
        conn = self.fresh_control()
        self.acquire(conn)
        conn.execute("INSERT INTO lease_processes VALUES('L-1', 4242, "
                     "'2026-12-21T00:00:00.000000Z', 'suite')")
        rows = conn.execute("SELECT pid, created_at FROM lease_processes").fetchall()
        self.assertEqual([tuple(r) for r in rows],
                         [(4242, "2026-12-21T00:00:00.000000Z")])

    def test_a_reused_pid_with_another_creation_time_is_another_process(self):
        conn = self.fresh_control()
        self.acquire(conn)
        conn.execute("INSERT INTO lease_processes VALUES('L-1', 4242, 'A', 'suite')")
        conn.execute("INSERT INTO lease_processes VALUES('L-1', 4242, 'B', 'suite')")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM lease_processes"
                                      ).fetchone()[0], 2)

    def test_the_remote_write_lease_is_one_row_per_repo(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO remote_write_lease VALUES"
                     "('example/repo', 'run-1', 'L-1', '2026-12-21T00:00:00', NULL, 'held')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO remote_write_lease VALUES"
                         "('example/repo', 'run-2', 'L-2', '2026-12-21T00:00:00', "
                         "NULL, 'held')")

    def test_only_one_slot_is_held_per_session(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO slot_leases(id, lane, session_id, taken_at, state) "
                     "VALUES('S-1', 's1/a', 'sid', '2026-12-21T00:00:00', 'held')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO slot_leases(id, lane, session_id, taken_at, state) "
                         "VALUES('S-2', 's1/a', 'sid', '2026-12-21T00:00:00', 'held')")


class RegisterConstraintTest(_Base):
    """AUT-1/AUT-2/AUT-7: typed predicates, sources, and a condition state."""

    def add_ticket(self, conn, key="PROJ-1"):
        conn.execute("INSERT INTO tickets(key, title, state, opened_at, updated_at) "
                     "VALUES(?, 'a ticket', 'CODING', '2026-12-21T00:00:00', "
                     "'2026-12-21T00:00:00')", (key,))

    def add_hold(self, conn, hold_id="H-1"):
        conn.execute("INSERT INTO owner_holds(id, scope, reason, source_id, state, "
                     "created_at) VALUES(?, 's1', 'a reason', 'C-1', 'held', "
                     "'2026-12-21T00:00:00')", (hold_id,))

    def test_a_predicate_outside_the_vocabulary_is_refused(self):
        conn = self.fresh_control()
        self.add_hold(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO hold_predicates(id, hold_id, seq, predicate_type, "
                         "ticket_key, ticket_state) VALUES('P-1', 'H-1', 1, "
                         "'expression', 'PROJ-1', 'DONE')")

    def test_a_predicate_has_no_free_expression_column(self):
        conn = self.fresh_control()
        names = columns(conn, "hold_predicates")
        for banned in ("expression", "predicate", "sql", "text"):
            self.assertNotIn(banned, names)

    def test_a_typed_predicate_needs_its_own_operand(self):
        conn = self.fresh_control()
        self.add_hold(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO hold_predicates(id, hold_id, seq, predicate_type) "
                         "VALUES('P-1', 'H-1', 1, 'ticket_status')")
        conn.execute("INSERT INTO hold_predicates(id, hold_id, seq, predicate_type, "
                     "ticket_key, ticket_state) VALUES('P-2', 'H-1', 2, "
                     "'ticket_status', 'PROJ-1', 'DONE')")

    def test_a_released_hold_names_its_release(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO owner_holds(id, scope, reason, source_id, state, "
                         "created_at) VALUES('H-1', 's1', 'r', 'C-1', 'released', "
                         "'2026-12-21T00:00:00')")

    def test_a_relay_grant_carries_its_session_and_sequence(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO grants(id, scope, state, source_id, source_kind, "
                         "created_at) VALUES('G-1', 's1', 'active', 'C-1', 'relay', "
                         "'2026-12-21T00:00:00')")
        conn.execute("INSERT INTO grants(id, scope, state, source_id, source_kind, "
                     "relay_session, relay_seq, created_at) VALUES('G-2', 's1', "
                     "'active', 'C-1', 'relay', 'sid', 3, '2026-12-21T00:00:00')")

    def test_only_one_live_grant_per_source_and_scope(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO grants(id, scope, state, source_id, source_kind, "
                     "created_at) VALUES('G-1', 's1', 'active', 'C-1', "
                     "'owner_comment', '2026-12-21T00:00:00')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO grants(id, scope, state, source_id, source_kind, "
                         "created_at) VALUES('G-2', 's1', 'active', 'C-1', "
                         "'owner_comment', '2026-12-21T00:00:00')")

    def test_a_grant_records_when_it_was_consumed(self):
        """A scoped grant passes exactly one action (row 1)."""
        conn = self.fresh_control()
        names = columns(conn, "grants")
        self.assertIn("consumed_at", names)
        self.assertIn("consumed_event_id", names)

    def test_a_definitional_ruling_closes_only_on_a_candidate(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO definitional_rulings(id, question, "
                         "owner_verbatim, condition_state, created_at) VALUES('D-1', "
                         "'q', 'the rule', 'CLOSED', '2026-12-21T00:00:00')")
        conn.execute("INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                     "condition_state, created_at) VALUES('D-2', 'q', 'the rule', "
                     "'OPEN', '2026-12-21T00:00:00')")

    def test_a_non_discriminating_measurement_carries_its_refusal(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                     "condition_state, created_at) VALUES('D-1', 'q', 'the rule', "
                     "'OPEN', '2026-12-21T00:00:00')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO measurements(id, definitional_id, script_path, "
                         "script_sha256, script_commit, run_by, started_at, "
                         "discriminating, refused_reason) VALUES('M-1', 'D-1', 's.py', "
                         "'abc', 'sha', 'gov', '2026-12-21T00:00:00', 1, 'refused')")
        conn.execute("INSERT INTO measurements(id, definitional_id, script_path, "
                     "script_sha256, script_commit, run_by, started_at, discriminating, "
                     "refused_reason) VALUES('M-2', 'D-1', 's.py', 'abc', 'sha', 'gov', "
                     "'2026-12-21T00:00:00', 0, 'same result for every candidate')")


class RecordShapeTest(_Base):
    """The shapes wave 2 writes: receipts, remote writes, waivers, incidents."""

    def add_ticket(self, conn, key="PROJ-1"):
        conn.execute("INSERT INTO tickets(key, title, state, opened_at, updated_at) "
                     "VALUES(?, 'a ticket', 'CODING', '2026-12-21T00:00:00', "
                     "'2026-12-21T00:00:00')", (key,))

    def receipt(self, conn, **overrides):
        row = {
            "id": "R-1", "ticket_key": "PROJ-1", "acceptance_item": "row 16",
            "assignment_id": "A-1", "provider_kind": "session",
            "provider_id": "sid", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": "tree", "observed_tree_hash": "tree",
            "terminal_status": "passed", "verified_tree": "tree",
            "usage_state": "unknown", "issued_by": "governor",
            "issued_at": "2026-12-21T00:00:00", "evidence_hash": "ev",
        }
        row.update(overrides)
        keys = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO receipts({keys}) VALUES({marks})",
                     tuple(row.values()))

    def test_a_receipt_missing_an_evidence_field_cannot_be_stored(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        for field in ("assignment_id", "provider_id", "input_hash", "artifact_hash",
                      "tree_hash", "terminal_status", "verified_tree", "issued_by",
                      "evidence_hash"):
            with self.subTest(field=field):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.receipt(conn, id="R-" + field, **{field: None})

    def test_a_receipt_has_one_ticket(self):
        """A 17-ticket receipt has no shape to be written in."""
        conn = self.fresh_control()
        self.add_ticket(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            self.receipt(conn, ticket_key=json.dumps(["PROJ-1", "PROJ-2"]))

    def test_a_receipt_records_both_the_tree_it_verified_and_the_one_it_saw(self):
        conn = self.fresh_control()
        self.add_ticket(conn)
        names = columns(conn, "receipts")
        self.assertIn("tree_hash", names)
        self.assertIn("observed_tree_hash", names)

    def test_a_remote_write_key_must_carry_the_prefix(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, target, "
                         "key_placement, body_hash, created_by, created_at) "
                         "VALUES('I-1', 'other:1', 'comment', 't', 'body', 'h', 'gov', "
                         "'2026-12-21T00:00:00')")
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, target, "
                     "key_placement, body_hash, created_by, created_at) "
                     "VALUES('I-2', 'bvh:I-2', 'comment', 't', 'body', 'h', 'gov', "
                     "'2026-12-21T00:00:00')")

    def test_one_result_row_per_intent(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, target, "
                     "key_placement, body_hash, created_by, created_at) "
                     "VALUES('I-1', 'bvh:I-1', 'comment', 't', 'body', 'h', 'gov', "
                     "'2026-12-21T00:00:00')")
        conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                     "VALUES('I-1', 'LANDED')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                         "VALUES('I-1', 'NOT_FOUND')")

    def test_a_result_outcome_is_from_the_list(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, target, "
                     "key_placement, body_hash, created_by, created_at) "
                     "VALUES('I-1', 'bvh:I-1', 'comment', 't', 'body', 'h', 'gov', "
                     "'2026-12-21T00:00:00')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO remote_write_results(intent_id, outcome) "
                         "VALUES('I-1', 'maybe')")

    def test_a_waiver_is_never_transferable(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO waivers(id, item, owner_source_id, text, "
                         "created_at, transferable) VALUES('W-1', 'row 17', 'C-1', 't', "
                         "'2026-12-21T00:00:00', 1)")

    def test_a_verdict_is_from_the_list(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO ab_runs(id, arm, tree_sha, manifest_hash, status) "
                     "VALUES('A-1', 'A', 'sha', 'm', 'complete')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, tree_sha, verdict, "
                         "compared_paths, created_at) VALUES('V-1', 's1', 'A-1', 'sha', "
                         "'GREEN', '[]', '2026-12-21T00:00:00')")
        conn.execute("INSERT INTO ab_verdicts(id, sprint, a_run, tree_sha, verdict, "
                     "compared_paths, created_at) VALUES('V-2', 's1', 'A-1', 'sha', "
                     "'NO OUTPUT CHANGE', '[]', '2026-12-21T00:00:00')")

    def test_a_closed_incident_names_its_record(self):
        conn = self.fresh_control()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                         "opened_at) VALUES('INC-1', 's1/a', 'f', '[]', 'closed', "
                         "'2026-12-21T00:00:00')")
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, opened_at, "
                     "closed_at, close_record, close_source_id) VALUES('INC-2', 's1/a', "
                     "'f', '[]', 'closed', '2026-12-21T00:00:00', "
                     "'2026-12-21T01:00:00', 'INC-2 closed by owner', 'C-1')")

    def test_one_open_incident_per_target(self):
        conn = self.fresh_control()
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, opened_at) "
                     "VALUES('INC-1', 's1/a', 'f', '[]', 'open', "
                     "'2026-12-21T00:00:00')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                         "opened_at) VALUES('INC-2', 's1/b', 'f', '[]', 'open', "
                         "'2026-12-21T00:00:00')")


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


class CompletenessTest(_Base):
    """Every requirement a wave-2 package names has its tables and columns."""

    def test_every_required_control_table_exists(self):
        conn = self.fresh_control()
        for requirement, tables in schema.REQUIRED_TABLES.items():
            with self.subTest(requirement=requirement):
                schema.require_tables(conn, tables)

    def test_every_required_trace_table_exists(self):
        conn = schema.open_trace(self.trace)
        self.addCleanup(conn.close)
        for requirement, tables in schema.TRACE_REQUIRED_TABLES.items():
            with self.subTest(requirement=requirement):
                schema.require_tables(conn, tables)

    def test_the_named_columns_are_present(self):
        conn = self.fresh_control()
        wanted = {
            "events": ("id", "seq", "revision_before", "revision_after",
                       "evidence_hash", "prev_hash", "chain_hash", "register_revision"),
            "remote_write_intents": ("intent_id", "key", "key_placement"),
            "remote_write_results": ("intent_id", "outcome", "read_back"),
            "receipts": ("assignment_id", "provider_kind", "provider_id",
                         "input_hash", "artifact_hash", "tree_hash",
                         "terminal_status", "verified_tree", "usage_state"),
            "leases": ("kind", "scope", "owner_id", "tmp_dir", "ends_at", "state",
                       "release_owner_id"),
            "lease_processes": ("pid", "created_at"),
            "owner_holds": ("scope", "reason", "source_id", "released_at",
                            "release_reason"),
            "hold_predicates": ("predicate_type", "ticket_key", "ticket_state",
                                "repo", "pr_number", "at_id", "ruling_id", "due_at"),
            "definitional_rulings": ("owner_verbatim", "condition_state",
                                     "chosen_candidate", "measurement_id"),
            "ruling_candidates": ("definitional_id", "candidate_key"),
            "measurements": ("script_sha256", "script_commit", "discriminating",
                             "refused_reason"),
            "sessions": ("sid", "name", "host_instance_id", "host_session_id",
                         "agent_id", "parent_sid", "lease_id", "bootstrap_line"),
            "usage": ("usage_state", "input_tokens", "credit_remaining"),
            "plans": ("ticket_key", "locator", "digest", "state"),
            "anchors": ("events_seq", "chain_head", "posted_readback", "state"),
            "loop_state": ("spec_hash", "state", "revision"),
            "advancement_gate": ("stop_unresolved", "job0_stale", "last_decision_at"),
            "journal_entries": ("source", "seq", "event", "payload"),
            "ab_verdicts": ("a_run", "b_run", "verdict", "noise_floor"),
            "waivers": ("verdict_id", "item", "owner_source_id", "transferable"),
            "incidents": ("lane", "target", "rules", "status", "close_record"),
        }
        for table, names in wanted.items():
            with self.subTest(table=table):
                present = columns(conn, table)
                for name in names:
                    self.assertIn(name, present, f"{table}.{name} is missing")

    def test_the_trace_store_carries_the_owner_message_row(self):
        conn = schema.open_trace(self.trace)
        self.addCleanup(conn.close)
        names = columns(conn, "owner_messages")
        for name in ("message_id", "session_id", "at", "turn_position", "text_hash",
                     "prompt_id", "attribution"):
            self.assertIn(name, names)

    def test_the_schema_summary_names_the_vocabulary(self):
        summary = schema.schema_summary()
        self.assertEqual(summary["control_version"], schema.CONTROL_VERSION)
        self.assertIn("mission", summary["vocabularies"])
        self.assertIn("ticket", summary["transitions"])
        self.assertTrue(summary["control_tables"])

    def test_an_empty_database_is_never_mistaken_for_a_healthy_one(self):
        """The one thing a fail-closed open must not do: report an empty store."""
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"")
        conn = schema.open_control(self.db)
        self.addCleanup(conn.close)
        self.assertTrue(schema.table_names(conn))


if __name__ == "__main__":
    unittest.main()
