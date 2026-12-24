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

    def source_file(self, rows, name="incidents.json"):
        """A real S1b store: the import reads its source, it never assumes one."""
        path = self.tmp / "state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                    "incidents": list(rows)}), encoding="utf-8")
        return path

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
        store.mark_imported(self.conn, imported=0,
                            path=self.source_file([]))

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
        rows = [{"id": "INC-1", "lane": "s1/a", "target": "f", "rules": [],
                 "status": "open", "opened_at": "t"}]
        with self.assertRaises(store.ImportAlreadyDone):
            store.mark_imported(self.conn, imported=1,
                                path=self.source_file(rows), rows=rows)

    def test_the_import_is_recorded_with_its_counts(self):
        rows = self.conn.execute("SELECT source, path, imported, skipped "
                                 "FROM incident_imports").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "json")
        self.assertEqual(rows[0]["path"], str(self.source_file([])))
        self.assertEqual(rows[0]["imported"], 0)
        self.assertEqual(rows[0]["skipped"], 0)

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
        store.mark_imported(self.conn, len(rows), self.source_file(rows), rows=rows)
        self.assertEqual(store.source(self.conn), "control.db")
        self.assertEqual(len(store.open_incidents(self.conn)), 2)
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertTrue(store.lane_blocked(self.conn, "s1/b"))

    def test_a_claim_that_does_not_match_refuses_and_nothing_lands(self):
        rows = [self.row("INC-1")]
        source = self.source_file(rows)
        with self.assertRaises(store.ImportRefused) as caught:
            store.mark_imported(self.conn, 5, source, rows=rows)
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
        rows = [self.row()]
        source = self.source_file(rows)
        with self.assertRaises(store.ImportRefused):
            store.mark_imported(self.conn, 2, source, rows=rows)
        store.mark_imported(self.conn, 1, source, rows=rows)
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
        store.mark_imported(self.conn, 1, self.source_file(rows), rows=rows)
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


class SourceFidelityTest(_Base):
    """F6: the import reads its source and compares every row with it."""

    def row(self, incident_id="INC-1", lane="s1/a", target="f",
            status="open", **extra):
        row = {"id": incident_id, "lane": lane, "target": target,
               "rules": ["k"], "status": status, "opened_at": "t"}
        row.update(extra)
        return row

    def refused(self, code, *args, **kwargs):
        with self.assertRaises(store.ImportRefused) as caught:
            store.mark_imported(self.conn, *args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM incidents"
                                           ).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM "
                                           "incident_imports").fetchone()[0], 0)

    def test_a_missing_source_refuses(self):
        self.refused("import_source_missing", 0, self.tmp / "state" / "nope.json")

    def test_a_truncated_source_refuses(self):
        path = self.tmp / "state" / "incidents.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = self.row()
        path.write_text(json.dumps({"incidents": [row]})[:-3], encoding="utf-8")
        self.refused("import_source_unreadable", 1, path, rows=[row])

    def test_a_non_utf8_source_refuses(self):
        path = self.tmp / "state" / "incidents.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"incidents": ["\xff\xfe"]}')
        self.refused("import_source_unreadable", 1, path, rows=[self.row()])

    def test_a_source_of_the_wrong_shape_refuses(self):
        path = self.tmp / "state" / "incidents.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"rows": []}), encoding="utf-8")
        self.refused("import_source_invalid", 1, path, rows=[self.row()])

    def test_a_row_with_another_lane_than_its_source_refuses(self):
        path = self.source_file([self.row()])
        self.refused("import_row_mismatch", 1, path,
                     rows=[self.row(lane="s1/b")])

    def test_a_row_with_another_target_than_its_source_refuses(self):
        path = self.source_file([self.row()])
        self.refused("import_row_mismatch", 1, path,
                     rows=[self.row(target="other")])

    def test_a_source_row_turned_closed_refuses(self):
        path = self.source_file([self.row()])
        closed = self.row(status="closed", closed_at="t", close_record="r",
                          close_source_id="C-1")
        self.refused("import_row_mismatch", 1, path, rows=[closed])

    def test_an_unknown_status_counts_as_open(self):
        odd = self.row(status="OPEN")
        path = self.source_file([odd])
        # skipping it is skipping an open incident
        self.refused("import_skips_open_incident", 0, path, skipped=1, rows=[])
        # and it cannot be stored as a closed incident either
        conn = self.conn
        path2 = self.source_file([odd], name="b.json")
        with self.assertRaises(store.ImportRefused):
            store.mark_imported(conn, 1, path2, rows=[odd], skipped=0)
        self.assertEqual(store.source(conn), "unmigrated")

    def test_a_count_that_is_not_a_count_refuses(self):
        path = self.source_file([self.row()])
        self.refused("import_count_invalid", -1, path)
        self.refused("import_count_invalid", 1, path, skipped=-2)

    def test_a_count_that_disagrees_with_the_source_refuses(self):
        rows = [self.row("INC-1"), self.row("INC-2"), self.row("INC-3")]
        path = self.source_file(rows)
        # two given, the source holds three, and nothing was skipped
        self.refused("import_count_mismatch", 2, path, rows=rows[:2])

    def test_a_row_whose_id_is_not_in_the_source_refuses(self):
        path = self.source_file([self.row("INC-1")])
        self.refused("import_row_unknown", 1, path,
                     rows=[self.row("INC-9")])

    def test_a_status_outside_the_vocabulary_refuses(self):
        odd = self.row(status="paused")
        path = self.source_file([odd])
        self.refused("import_row_status_unknown", 1, path, rows=[odd])

    def test_a_row_without_its_opened_at_refuses(self):
        # A missing column used to raise KeyError out of the import; it is
        # import_row_invalid like any other row the store cannot hold.
        broken = self.row("INC-1")
        del broken["opened_at"]
        path = self.source_file([broken])
        self.refused("import_row_invalid", 1, path, rows=[broken])

    def test_a_row_the_store_cannot_hold_refuses(self):
        # A row that is already there, imported again as closed: the insert
        # meets the primary key and the import says import_row_invalid. (A row
        # missing opened_at raises KeyError instead — reported, not fixed here.)
        self.add_incident("INC-1")
        closed = self.row("INC-1", status="closed", closed_at="t",
                          close_record="r", close_source_id="C-1")
        path = self.source_file([closed])
        with self.assertRaises(store.ImportRefused) as caught:
            store.mark_imported(self.conn, 1, path, rows=[closed])
        self.assertEqual(caught.exception.code, "import_row_invalid")
        self.assertEqual(store.source(self.conn), "unmigrated")

    def test_one_target_under_two_lanes_imports_both(self):
        rows = [self.row("INC-1", "s1/a", "shared.txt"),
                self.row("INC-2", "s1/b", "shared.txt")]
        store.mark_imported(self.conn, 2, self.source_file(rows), rows=rows)
        self.assertEqual(len(store.open_incidents(self.conn)), 2)
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertTrue(store.lane_blocked(self.conn, "s1/b"))

    def test_a_duplicate_open_row_merges_and_is_counted(self):
        rows = [self.row("INC-1"), self.row("INC-2")]
        store.mark_imported(self.conn, 2, self.source_file(rows), rows=rows)
        merged = self.conn.execute("SELECT imported, merged FROM "
                                   "incident_imports").fetchone()
        self.assertEqual(tuple(merged), (2, 1))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM incidents"
                                           ).fetchone()[0], 1)
        # the merged source row is still open in the JSON and unknown to the
        # store, so it is an orphan: one open incident more, on that same lane
        self.assertEqual(sorted(row["id"] for row in store.open_incidents(self.conn)),
                         ["INC-1", "INC-2"])

    def test_a_subset_whose_skips_add_up_still_refuses_an_open_row(self):
        rows = [self.row("INC-1"), self.row("INC-2", target="g")]
        path = self.source_file(rows)
        with self.assertRaises(store.ImportRefused) as caught:
            store.mark_imported(self.conn, 0, path, skipped=2, rows=[])
        self.assertEqual(caught.exception.code, "import_skips_open_incident")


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


class WriterTest(_Base):
    """P11-B: the two writers, inside the caller's transaction, and their event.

    `open_incident` and `close_incident` never begin or commit: the caller's
    `BEGIN IMMEDIATE` is the unit, so a rollback leaves neither the row nor the
    event, and the marker is read inside that same unit.
    """

    def migrated(self):
        store.mark_imported(self.conn, imported=0, path=self.source_file([]))

    def events(self):
        return self.conn.execute(
            "SELECT id, payload FROM events WHERE entity_type='incident' "
            "ORDER BY seq").fetchall()

    def test_the_row_and_its_event_land_together_or_not_at_all(self):
        self.migrated()
        self.conn.execute("BEGIN IMMEDIATE")
        row = store.open_incident(self.conn, "INC-1", "s1/a", "art.txt",
                                  ["openai-style-key"])
        self.assertEqual(row["id"], "INC-1")
        self.assertEqual(row["rules"], '["openai-style-key"]')
        self.assertEqual([one["id"] for one in self.events()],
                         ["incident:INC-1:open:1"])
        self.conn.execute("ROLLBACK")
        self.assertEqual(store.open_incidents(self.conn), [])
        self.assertEqual(self.events(), [])

    def test_the_writer_refuses_an_unmigrated_store(self):
        with self.assertRaises(schema.IncidentsUnmigrated):
            store.open_incident(self.conn, "INC-1", "s1/a", "art.txt", ["k"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM incidents"
                                           ).fetchone()[0], 0)

    def test_a_repeat_open_merges_the_rule_and_writes_one_event_per_call(self):
        self.migrated()
        self.conn.execute("BEGIN IMMEDIATE")
        first = store.open_incident(self.conn, "INC-1", "s1/a", "art.txt",
                                    ["openai-style-key"])
        second = store.open_incident(self.conn, "INC-2", "s1/a", "art.txt",
                                     ["github-token"])
        self.conn.execute("COMMIT")
        self.assertEqual(first["id"], "INC-1")
        self.assertEqual(second["id"], "INC-1")
        self.assertEqual(json.loads(second["rules"]),
                         ["github-token", "openai-style-key"])
        self.assertEqual(len(store.open_incidents(self.conn)), 1)
        self.assertEqual(len(self.events()), 2)

    def test_the_close_writer_sets_the_record_and_writes_its_event(self):
        self.migrated()
        self.conn.execute("BEGIN IMMEDIATE")
        store.open_incident(self.conn, "INC-1", "s1/a", "art.txt", ["k"])
        self.conn.execute("COMMIT")
        self.conn.execute("BEGIN IMMEDIATE")
        closed = store.close_incident(self.conn, "INC-1", "closed INC-1",
                                      "owner-comment-1", at="2026-12-24T00:00:00")
        self.conn.execute("COMMIT")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["close_channel"], "possible")
        self.assertEqual([one["id"] for one in self.events()],
                         ["incident:INC-1:open:1", "incident:INC-1:close:2"])
        with self.assertRaises(ValueError) as caught:
            store.close_incident(self.conn, "INC-1", "again INC-1", "C-2")
        self.assertIn("already closed", str(caught.exception))

    def test_the_frozen_status_check_refuses_a_close_without_its_record(self):
        self.migrated()
        self.conn.execute("BEGIN IMMEDIATE")
        store.open_incident(self.conn, "INC-1", "s1/a", "art.txt", ["k"])
        self.conn.execute("COMMIT")
        with self.assertRaises(Exception):
            self.conn.execute("UPDATE incidents SET status='closed' "
                              "WHERE id='INC-1'")


if __name__ == "__main__":
    unittest.main()
