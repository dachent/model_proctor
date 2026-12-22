#!/usr/bin/env python3
"""The incident store once control.db exists: an unmigrated store refuses.

S1b left one hole open on purpose: `incidents.json` missing means "no
incidents", because before S2 there was nothing else it could mean. The moment
`control.db` exists that reading is wrong — deleting the JSON file would
release every blocked lane. So the source is recorded in `schema_meta`, a new
store starts `unmigrated`, and every read refuses until the import has actually
run. The import itself is P11's; this suite pins the gate.

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import incidents_store as store  # noqa: E402
import state_schema as schema  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-incidents-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.conn = store.open_store(self.db, create=True)
        self.addCleanup(self.conn.close)

    def add_incident(self, incident_id="INC-1", lane="s1/a", target="art.txt",
                     status="open", closed=False):
        self.conn.execute(
            "INSERT INTO incidents(id, lane, target, rules, status, opened_at, "
            "closed_at, close_record, close_source_id) VALUES(?, ?, ?, '[\"key\"]', "
            "?, '2026-12-21T00:00:00', ?, ?, ?)",
            (incident_id, lane, target, status,
             "2026-12-21T01:00:00" if closed else None,
             "INC-1 closed by owner" if closed else None,
             "C-1" if closed else None))


class UnmigratedTest(_Base):
    """The carry item: a missing JSON store is not 'no incidents'."""

    def test_a_new_store_is_unmigrated(self):
        self.assertEqual(store.source(self.conn), "unmigrated")

    def test_reading_an_unmigrated_store_refuses_even_with_no_json_file(self):
        json_store = self.tmp / "state" / "incidents.json"
        self.assertFalse(json_store.exists())
        with self.assertRaises(schema.IncidentsUnmigrated):
            store.open_incidents(self.conn)

    def test_an_unmigrated_store_keeps_the_lane_blocked(self):
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        with self.assertRaises(store.incidents.LaneBlocked) as caught:
            store.require_lane(self.conn, "s1/a")
        self.assertIn("incidents_unmigrated", str(caught.exception))

    def test_a_half_moved_source_refuses(self):
        self.conn.execute("UPDATE schema_meta SET value='half-moved' WHERE key=?",
                          (schema.INCIDENTS_SOURCE_KEY,))
        with self.assertRaises(schema.IncidentsUnmigrated):
            store.open_incidents(self.conn)

    def test_a_missing_store_refuses_rather_than_reading_empty(self):
        other = self.tmp / "state2" / "control.db"
        with self.assertRaises(schema.SchemaRefused):
            store.open_store(other, create=False)


class MigratedTest(_Base):
    def setUp(self):
        super().setUp()
        store.mark_imported(self.conn, imported=0, path="incidents.json")

    def test_a_migrated_empty_store_is_no_incidents(self):
        self.assertEqual(store.source(self.conn), "control.db")
        self.assertEqual(store.open_incidents(self.conn), [])
        self.assertFalse(store.lane_blocked(self.conn, "s1/a"))

    def test_an_open_incident_blocks_only_its_lane(self):
        self.add_incident()
        self.assertEqual([row["id"] for row in store.open_incidents(self.conn)],
                         ["INC-1"])
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertFalse(store.lane_blocked(self.conn, "s1/b"))
        with self.assertRaises(store.incidents.LaneBlocked):
            store.require_lane(self.conn, "s1/a")
        store.require_lane(self.conn, "s1/b")

    def test_custody_for_a_blocked_lane_is_refused(self):
        self.add_incident()
        with self.assertRaises(store.incidents.CustodyRefused):
            store.require_custody(self.conn, lane="s1/a", target="out.txt")
        store.require_custody(self.conn, lane="s1/b", target="out.txt")

    def test_custody_of_the_tainted_artifact_is_refused_for_another_lane(self):
        self.add_incident(target="shared.txt")
        with self.assertRaises(store.incidents.CustodyRefused):
            store.require_custody(self.conn, lane="s1/b", target="shared.txt")

    def test_a_closed_incident_blocks_nothing(self):
        self.add_incident(status="closed", closed=True)
        self.assertFalse(store.lane_blocked(self.conn, "s1/a"))

    def test_a_second_import_is_refused(self):
        with self.assertRaises(store.ImportAlreadyDone):
            store.mark_imported(self.conn, imported=1, path="incidents.json")

    def test_the_import_is_recorded_with_its_counts(self):
        rows = self.conn.execute("SELECT source, path, imported, skipped "
                                 "FROM incident_imports").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "json")
        self.assertEqual(rows[0]["path"], "incidents.json")

    def test_an_unreadable_store_keeps_the_lane_blocked(self):
        self.conn.close()
        self.db.write_bytes(b"not a database" * 20)
        with self.assertRaises(schema.SchemaRefused):
            store.open_store(self.db)
        self.assertTrue(store.lane_blocked_path(self.db, "s1/a"))


class ImportTransactionTest(_Base):
    """A2: the rows, the record and the marker land together, or not at all."""

    def row(self, incident_id="INC-9", lane="s1/a", target="art.txt"):
        return {"id": incident_id, "lane": lane, "target": target,
                "rules": "[]", "status": "open",
                "opened_at": "2026-12-21T00:00:00"}

    def test_the_rows_the_record_and_the_marker_land_together(self):
        rows = [self.row("INC-1", "s1/a", "shared.txt"),
                self.row("INC-2", "s1/b", "shared.txt")]
        store.mark_imported(self.conn, len(rows), "incidents.json", rows=rows)
        self.assertEqual(store.source(self.conn), "control.db")
        self.assertEqual(len(store.open_incidents(self.conn)), 2)
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertTrue(store.lane_blocked(self.conn, "s1/b"))

    def test_a_claim_that_does_not_match_refuses_and_nothing_lands(self):
        rows = [self.row("INC-1")]
        with self.assertRaises(store.ImportRefused) as caught:
            store.mark_imported(self.conn, 5, "incidents.json", rows=rows)
        self.assertEqual(caught.exception.code, "import_rows_mismatch")
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM incidents"
                                           ).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM incident_imports"
                                           ).fetchone()[0], 0)
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))

    def test_a_count_that_is_not_a_number_refuses(self):
        for value in (None, "2", -1, True):
            with self.subTest(value=value):
                with self.assertRaises(store.ImportRefused):
                    store.mark_imported(self.conn, value, "incidents.json")
                self.assertEqual(store.source(self.conn), "unmigrated")

    def test_a_failed_import_can_be_retried(self):
        with self.assertRaises(store.ImportRefused):
            store.mark_imported(self.conn, 1, "incidents.json")
        rows = [self.row()]
        store.mark_imported(self.conn, 1, "incidents.json", rows=rows)
        self.assertEqual(store.source(self.conn), "control.db")


class SourceGuardTest(_Base):
    """B7: an open incident in the store may not be skipped by the import."""

    def test_an_open_incident_cannot_be_skipped(self):
        source = self.tmp / "state" / "incidents.json"
        source.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"id": "INC-1", "lane": "s1/a", "target": "f", "rules": ["k"],
                 "status": "open", "opened_at": "2026-12-21T00:00:00"},
                {"id": "INC-2", "lane": "s1/b", "target": "f", "rules": ["k"],
                 "status": "open", "opened_at": "2026-12-21T00:00:00"}]
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": rows}), encoding="utf-8")
        with self.assertRaises(store.ImportRefused) as caught:
            store.mark_imported(self.conn, 0, source, skipped=2, rows=[])
        self.assertEqual(caught.exception.code, "import_skips_open_incident")
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))

    def test_the_full_store_imports(self):
        source = self.tmp / "state" / "incidents.json"
        source.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"id": "INC-1", "lane": "s1/a", "target": "f", "rules": ["k"],
                 "status": "open", "opened_at": "2026-12-21T00:00:00"}]
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": rows}), encoding="utf-8")
        store.mark_imported(self.conn, 1, source, rows=rows)
        self.assertEqual(store.source(self.conn), "control.db")
        self.assertEqual([row["id"] for row in store.open_incidents(self.conn)],
                         ["INC-1"])

    def test_s1b_rules_as_a_list_import(self):
        """S1b's store holds `rules` as a list; the column holds its JSON."""
        rows = [{"id": "INC-9", "lane": "s1/a", "target": "f",
                 "rules": ["openai-style-key"], "status": "open",
                 "opened_at": "2026-12-21T00:00:00"}]
        store.mark_imported(self.conn, 1, "incidents.json", rows=rows)
        stored = self.conn.execute("SELECT rules FROM incidents WHERE id='INC-9'"
                                   ).fetchone()[0]
        self.assertEqual(json.loads(stored), ["openai-style-key"])


class ErrorIsBlockedTest(_Base):
    """B4: any error refuses or reads as blocked, never as not blocked."""

    def test_a_closed_connection_is_blocked(self):
        conn = store.open_store(self.db, create=True)
        conn.close()
        self.assertTrue(store.lane_blocked(conn, "s1/a"))
        with self.assertRaises(store.incidents.LaneBlocked):
            store.require_lane(conn, "s1/a")

    def test_a_store_without_the_incident_tables_is_blocked(self):
        conn = self.conn
        conn.execute("DROP TABLE incidents")
        self.assertTrue(store.lane_blocked(conn, "s1/a"))
        with self.assertRaises(store.incidents.LaneBlocked):
            store.require_lane(conn, "s1/a")

    def test_a_corrupt_file_is_blocked(self):
        self.conn.close()
        self.db.write_bytes(b"not a database" * 40)
        self.assertTrue(store.lane_blocked_path(self.db, "s1/a"))


class SchemaRefusalTest(unittest.TestCase):
    def test_a_connection_without_the_incident_tables_refuses(self):
        tmp = Path(tempfile.mkdtemp(prefix="bvh-incidents-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO schema_meta VALUES('incidents_source', 'control.db')")
        with self.assertRaises(schema.SchemaRefused) as caught:
            store.open_incidents(conn)
        self.assertEqual(caught.exception.code, "schema_incomplete")


if __name__ == "__main__":
    unittest.main()
