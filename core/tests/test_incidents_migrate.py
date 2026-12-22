#!/usr/bin/env python3
"""P11: S1b's incident store onto control.db — the import and its record.

S1b's store is one JSON file, and before S2 a missing file meant "no
incidents". Once `control.db` is the store in force that reading is wrong:
deleting the file would release every blocked lane. So the import is an act
with a record, and it is refused when it cannot be faithful:

  * a missing source refuses (`import_source_missing`) and the lanes stay
    blocked — the store is never read as empty;
  * after an import the source is recorded with its digest; a second import
    refuses even when the file has since been deleted, and a deletion is
    reported (`missing`), never read as nothing;
  * a machine where no JSON store ever existed migrates only by an explicit,
    recorded "no source existed" import, which names who said so.

Two lanes may hold the same target; both import and both stay blocked, because
an open incident is unique on (lane, target) and not on the target alone.

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import incidents_migrate as migrate  # noqa: E402
import incidents_store as store  # noqa: E402
import state_schema as schema  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-incident-migrate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.conn = store.open_store(self.db, create=True)
        self.addCleanup(self.conn.close)
        self.json_path = self.tmp / "state" / "incidents.json"

    def write_source(self, rows, name="incidents.json"):
        path = self.tmp / "state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                    "incidents": list(rows)}), encoding="utf-8")
        return path

    def row(self, incident_id="INC-1", lane="s1/a", target="logs/wire.jsonl",
            rules=("openai-style-key",), status="open"):
        row = {"id": incident_id, "lane": lane, "session": "s-" + lane,
               "target": target, "rules": list(rules), "status": status,
               "opened_at": "2026-12-21T00:00:00"}
        if status == "closed":
            row["closed"] = {"at": "2026-12-21T01:00:00",
                             "record": f"{incident_id} closed by the owner",
                             "source_id": "C-1", "role": "owner",
                             "channel": "possible"}
        return row

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(store.ImportRefused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class Import(_Base):
    """The acceptance items of P11, plus the record the import leaves."""

    def test_a_deleted_json_store_is_refused_not_empty(self):
        """`sto-4-missing-store-not-no-incidents`: no file is never 'no incidents'."""
        # 1. Before any import: a missing source refuses and nothing reads empty.
        self.assertFalse(self.json_path.exists())
        self.refused("import_source_missing", migrate.import_json, self.conn,
                     self.json_path)
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        with self.assertRaises(schema.IncidentsUnmigrated):
            store.open_incidents(self.conn)
        self.assertEqual(migrate.source_state(self.conn, self.json_path),
                         "not_imported")

        # 2. A real import, then the file is deleted: the deletion is not an
        # empty store, and a second import is refused however the file looks.
        rows = [self.row("INC-1")]
        migrate.import_json(self.conn, self.write_source(rows))
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.json_path.unlink()
        with self.assertRaises(store.ImportAlreadyDone):
            migrate.import_json(self.conn, self.json_path)
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertEqual([row["id"] for row in store.open_incidents(self.conn)],
                         ["INC-1"])
        self.assertEqual(migrate.source_state(self.conn, self.json_path),
                         "missing")
        self.assertEqual(store.source(self.conn), "control.db")

    def test_two_lanes_import_the_same_target_and_both_stay_blocked(self):
        """`sto-4-seeded-key-blocks-one-lane`: the key is (lane, target)."""
        rows = [self.row("INC-1", lane="s1/a", target="shared/out.txt"),
                self.row("INC-2", lane="s1/b", target="shared/out.txt")]
        recorded = migrate.import_json(self.conn, self.write_source(rows))
        self.assertEqual(recorded["imported"], 2)
        self.assertEqual(sorted(row["id"] for row in
                                store.open_incidents(self.conn)),
                         ["INC-1", "INC-2"])
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertTrue(store.lane_blocked(self.conn, "s1/b"))

    def test_a_seeded_key_blocks_its_lane_and_no_other(self):
        rows = [self.row("INC-1", lane="s1/a")]
        migrate.import_json(self.conn, self.write_source(rows))
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertFalse(store.lane_blocked(self.conn, "s1/b"))
        with self.assertRaises(store.incidents.LaneBlocked):
            store.require_lane(self.conn, "s1/a")
        store.require_lane(self.conn, "s1/b")
        stored = self.conn.execute("SELECT rules, status FROM incidents").fetchone()
        self.assertEqual(json.loads(stored["rules"]), ["openai-style-key"])
        self.assertEqual(stored["status"], "open")

    def test_the_import_records_the_source_its_digest_and_its_counts(self):
        rows = [self.row("INC-1"), self.row("INC-2", lane="s1/c")]
        path = self.write_source(rows)
        recorded = migrate.import_json(self.conn, path)
        self.assertEqual(recorded["source"], "json")
        self.assertEqual(recorded["path"], str(path))
        self.assertEqual((recorded["imported"], recorded["skipped"],
                          recorded["merged"]), (2, 0, 0))
        self.assertEqual(len(recorded["sha256"]), 64)
        self.assertEqual(migrate.source_state(self.conn, path), "unchanged")
        self.assertEqual([row["id"] for row in migrate.imports(self.conn)],
                         [recorded["id"]])

    def test_a_source_edited_after_the_import_is_reported_not_reimported(self):
        path = self.write_source([self.row("INC-1"),
                                  self.row("INC-2", lane="s1/b")])
        migrate.import_json(self.conn, path)
        self.assertEqual(migrate.source_state(self.conn, path), "unchanged")
        path.write_text(json.dumps({"incidents": [self.row("INC-1")]}),
                        encoding="utf-8")
        self.assertEqual(migrate.source_state(self.conn, path), "changed")
        with self.assertRaises(store.ImportAlreadyDone):
            migrate.import_json(self.conn, path)
        self.assertEqual(len(store.open_incidents(self.conn)), 2)

    def test_an_empty_source_imports_as_a_migrated_empty_store(self):
        recorded = migrate.import_json(self.conn, self.write_source([]))
        self.assertEqual(recorded["imported"], 0)
        self.assertEqual(store.open_incidents(self.conn), [])
        self.assertFalse(store.lane_blocked(self.conn, "s1/a"))

    def test_an_unreadable_source_refuses_and_leaves_the_lanes_blocked(self):
        path = self.tmp / "state" / "incidents.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"incidents": [', encoding="utf-8")
        self.refused("import_source_unreadable", migrate.import_json, self.conn,
                     path)
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))

    def test_a_closed_source_row_imports_with_its_record(self):
        rows = [self.row("INC-1", status="closed")]
        migrate.import_json(self.conn, self.write_source(rows))
        self.assertFalse(store.lane_blocked(self.conn, "s1/a"))
        stored = self.conn.execute("SELECT status, close_record, close_source_id "
                                   "FROM incidents WHERE id='INC-1'").fetchone()
        self.assertEqual(tuple(stored), ("closed", "INC-1 closed by the owner",
                                         "C-1"))

    def test_a_closed_connection_refuses_rather_than_importing(self):
        self.conn.close()
        path = self.write_source([self.row("INC-1")])
        with self.assertRaises((store.StoreUnreadable, store.ImportRefused,
                                schema.SchemaRefused)):
            migrate.import_json(self.conn, path)

    def test_imports_of_an_unmigrated_store_is_empty_and_never_invented(self):
        self.assertEqual(migrate.imports(self.conn), [])


class NoSource(_Base):
    """The S2-IF round-4 carry: an explicit, recorded 'no source existed'."""

    def test_no_source_import_is_recorded_and_migrates_the_store(self):
        self.assertFalse(self.json_path.exists())
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        recorded = migrate.import_no_source(
            self.conn, self.json_path, actor="lead", source_id="C-77",
            reason="the machine never had a JSON incident store")
        self.assertEqual(recorded["source"], "no_source")
        self.assertEqual((recorded["imported"], recorded["skipped"],
                          recorded["merged"]), (0, 0, 0))
        self.assertIn("no source existed", recorded["note"])
        self.assertIn("lead", recorded["note"])
        self.assertIn("C-77", recorded["note"])
        self.assertIn("never had a JSON incident store", recorded["note"])
        self.assertEqual(store.source(self.conn), "control.db")
        self.assertEqual(store.open_incidents(self.conn), [])
        self.assertFalse(store.lane_blocked(self.conn, "s1/a"))
        self.assertEqual(migrate.source_state(self.conn, self.json_path),
                         "no_source")

    def test_a_no_source_import_refuses_when_a_source_exists(self):
        self.write_source([self.row("INC-1")])
        self.refused("import_source_present", migrate.import_no_source,
                     self.conn, self.json_path, actor="lead", source_id="C-77")
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))

    def test_a_path_that_cannot_be_read_is_not_absent(self):
        self.json_path.mkdir(parents=True, exist_ok=True)
        self.refused("import_source_present", migrate.import_no_source,
                     self.conn, self.json_path, actor="lead", source_id="C-77")
        self.assertEqual(store.source(self.conn), "unmigrated")

    def test_the_act_names_who_said_so(self):
        self.refused("import_record_incomplete", migrate.import_no_source,
                     self.conn, self.json_path, actor="", source_id="C-77")
        self.refused("import_record_incomplete", migrate.import_no_source,
                     self.conn, self.json_path, actor="lead", source_id=" ")
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertEqual(migrate.imports(self.conn), [])

    def test_a_second_no_source_import_is_refused(self):
        migrate.import_no_source(self.conn, self.json_path, actor="lead",
                                 source_id="C-77")
        with self.assertRaises(store.ImportAlreadyDone):
            migrate.import_no_source(self.conn, self.json_path, actor="lead",
                                     source_id="C-78")
        self.assertEqual(len(migrate.imports(self.conn)), 1)

    def test_no_source_after_an_import_is_refused(self):
        migrate.import_json(self.conn, self.write_source([]))
        self.json_path.unlink()
        with self.assertRaises(store.ImportAlreadyDone):
            migrate.import_no_source(self.conn, self.json_path, actor="lead",
                                     source_id="C-77")
        self.assertEqual(migrate.imports(self.conn)[0]["source"], "json")


class RecordTest(_Base):
    """A record of the wrong shape is refused, never read as a clean import."""

    def test_an_unknown_recorded_source_refuses(self):
        self.conn.execute(
            "INSERT INTO incident_imports(id, at, source, path, imported, "
            "skipped, merged) VALUES('IMP-1', 't', 'somewhere', 'p', 0, 0, 0)")
        schema.set_incidents_source(self.conn, "control.db")
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.source_state(self.conn, self.json_path)
        self.assertEqual(caught.exception.code, "import_record_unknown")

    def test_a_migrated_store_with_no_import_record_refuses(self):
        migrate.import_json(self.conn, self.write_source([]))
        self.conn.execute("DELETE FROM incident_imports")
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.source_state(self.conn, self.json_path)
        self.assertEqual(caught.exception.code, "import_record_missing")

    def test_a_store_without_the_import_table_refuses(self):
        self.conn.execute("DROP TABLE incident_imports")
        with self.assertRaises((store.StoreUnreadable, schema.SchemaRefused)):
            migrate.imports(self.conn)
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))


if __name__ == "__main__":
    unittest.main()
