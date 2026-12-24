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
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import incidents  # noqa: E402
import incidents_migrate as migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import incidents_store as store  # noqa: E402
import state_schema as schema  # noqa: E402


def _make_junction(link, target):
    """A directory junction (no privilege needed, unlike a symlink)."""
    if os.name != "nt":
        return False
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    return result.returncode == 0


def _is_reparse(path):
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    return bool(getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(info.st_mode)


class _Base(unittest.TestCase):
    def setUp(self):
        # resolved: an 8.3 TEMP (LONGNA~1) makes every path in this file short,
        # and a junction's target would then never equal the path compared
        self.tmp = Path(tempfile.mkdtemp(
            prefix="bvh-incident-migrate-")).resolve()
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

    def test_a_store_without_its_incident_source_is_not_read_as_empty(self):
        # `_source_marker` cannot say where the incidents in this store came
        # from; the import refuses rather than treating it as unmigrated.
        self.conn.execute("DELETE FROM schema_meta WHERE key=?",
                          (schema.INCIDENTS_SOURCE_KEY,))
        self.conn.commit()
        rows = [self.row("INC-1")]
        self.refused("import_store_unreadable", migrate.import_json, self.conn,
                     self.write_source(rows))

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
        path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                    "incidents": [self.row("INC-1")]}),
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

    def act(self, **overrides):
        values = dict(role="owner", actor="lead", source_id="C-77")
        values.update(overrides)
        return migrate.import_no_source(self.conn, **values)

    def test_no_source_import_is_recorded_and_migrates_the_store(self):
        self.assertFalse(self.json_path.exists())
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        recorded = self.act(reason="the machine never had a JSON incident store")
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
        self.assertEqual(migrate.source_state(self.conn), "no_source")

    def test_a_no_source_import_refuses_when_a_source_exists(self):
        self.write_source([self.row("INC-1")])
        self.refused("import_source_present", self.act)
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))

    def test_a_directory_at_the_path_is_not_a_source(self):
        self.json_path.mkdir(parents=True, exist_ok=True)
        self.refused("import_source_invalid", self.act)
        self.assertEqual(store.source(self.conn), "unmigrated")

    def test_the_act_names_who_said_so(self):
        self.refused("import_record_incomplete", self.act, actor="")
        self.refused("import_record_incomplete", self.act, source_id=" ")
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertEqual(migrate.imports(self.conn), [])

    def test_a_second_no_source_import_is_refused(self):
        self.act()
        with self.assertRaises(store.ImportAlreadyDone):
            self.act(source_id="C-78")
        self.assertEqual(len(migrate.imports(self.conn)), 1)

    def test_no_source_after_an_import_is_refused(self):
        migrate.import_json(self.conn, self.write_source([]))
        self.json_path.unlink()
        with self.assertRaises(store.ImportAlreadyDone):
            self.act()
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


# ---------------------------------------------------------------------------
# Round 2: the source document, the record, one read, and one transaction.
# ---------------------------------------------------------------------------

class SourceDocument(_Base):
    """B3 and the nits: a document or row `incidents.py` would refuse is refused.

    S1b's reader requires the document schema and an incidents list; a wrong or
    missing schema is not "no incidents", so the import refuses it and the lanes
    stay blocked. A malformed row is a documented refusal, never a bare KeyError,
    TypeError or UnicodeEncodeError from deep inside the import.
    """

    def raw(self, payload, name="incidents.json"):
        path = self.tmp / "state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def doc(self, *rows, **extra):
        payload = {"schema": "bvh.incidents/v1", "incidents": list(rows)}
        payload.update(extra)
        return json.dumps(payload).encode("utf-8")

    def source_row(self, incident_id="INC-1", **extra):
        row = {"schema": "bvh.incidents/v1", "id": incident_id,
               "lane": "s1/a", "session": "sess", "target": "t.txt",
               "rules": ["r1"], "status": "open",
               "opened_at": "2026-12-21T00:00:00", "closed": None}
        row.update(extra)
        return row

    def refused_document(self, payload, code=None, store_conn=None):
        conn = store_conn if store_conn is not None else self.conn
        path = self.raw(payload)
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_json(conn, path)
        if code:
            self.assertEqual(caught.exception.code, code, str(caught.exception))
        self.assertEqual(store.source(conn), "unmigrated")
        self.assertTrue(store.lane_blocked(conn, "s1/a"))
        self.assertEqual(migrate.imports(conn), [])
        return caught.exception

    def test_a_document_without_the_schema_is_refused(self):
        for payload in (b'{"incidents": []}', b"[]", b"", b'{"incidents": [',
                        b'{"schema": "other/v9", "incidents": []}',
                        b'{"schema": null, "incidents": []}',
                        b'{"schema": "bvh.incidents/v1"}',
                        b'{"schema": "bvh.incidents/v1", "incidents": {}}',
                        b'{"incidents": [{"id": "INC-1", "lane": "s1/a", '
                        b'"target": "t", "status": "open", '
                        b'"opened_at": "t"}]}'):
            with self.subTest(payload=payload[:40]):
                self.refused_document(payload)

    def test_a_row_that_only_carries_the_schema_is_refused(self):
        self.refused_document(self.doc({"schema": "bvh.incidents/v1"}))

    def test_the_schema_is_the_one_incidents_py_reads(self):
        import incidents
        self.assertEqual(migrate.SCHEMA, incidents.SCHEMA)
        self.refused_document(b'{"schema": "' + incidents.SCHEMA.encode()
                              + b'"", "incidents": []}')

    def test_a_duplicate_json_key_is_refused(self):
        row = json.dumps(self.source_row()).encode("utf-8")
        self.refused_document(
            b'{"schema":"bvh.incidents/v1","incidents":[' + row
            + b'],"incidents":[]}', "import_source_duplicate_key")
        doubled = row.replace(b'"status": "open"',
                              b'"status": "open", "status": "closed"')
        self.refused_document(
            b'{"schema":"bvh.incidents/v1","incidents":[' + doubled + b']}',
            "import_source_duplicate_key")

    def test_a_bom_or_a_non_utf8_source_is_refused(self):
        payload = self.doc(self.source_row())
        self.refused_document(b"\xef\xbb\xbf" + payload,
                              "import_source_unreadable")
        cp1252 = json.dumps({"schema": "bvh.incidents/v1",
                             "incidents": [self.source_row(target="d\u00e9")]},
                            ensure_ascii=False).encode("cp1252")
        self.refused_document(cp1252, "import_source_unreadable")

    def test_a_malformed_row_is_a_documented_refusal(self):
        base = self.source_row()
        bad = []
        for field in ("id", "lane", "target", "opened_at"):
            for value in (None, 7, "", "   "):
                row = dict(base)
                row[field] = value
                bad.append((f"{field}={value!r}", row))
            row = dict(base)
            row.pop(field)
            bad.append((f"{field} absent", row))
        for status in ("Open", "OPEN", "Closed", "resolved", "", None, 0, False,
                       " closed"):
            row = dict(base)
            row["status"] = status
            bad.append((f"status={status!r}", row))
        row = dict(base)
        row.pop("status")
        bad.append(("status absent", row))
        for label, change in (("int id", {"id": 5}),
                              ("int session", {"session": 5}),
                              ("rules with an int", {"rules": [1]}),
                              ("lone surrogate target", {"target": "\ud800x"}),
                              ("closed without a record", {"status": "closed"}),
                              ("closed with a bad record",
                               {"status": "closed", "closed": {"at": "t"}}),
                              ("open with a close record",
                               {"closed": {"at": "t", "record": "INC-1 closed",
                                           "source_id": "C-1"}})):
            row = dict(base)
            row.update(change)
            bad.append((label, row))
        for label, row in bad:
            with self.subTest(label):
                self.refused_document(self.doc(row))

    def test_a_closed_row_without_its_record_names_what_is_missing(self):
        row = dict(self.source_row(), status="closed")
        exc = self.refused_document(self.doc(row))
        self.assertEqual(exc.code, "import_row_invalid")
        self.assertIn("needs", str(exc))
        for missing in ("closed_at", "close_record", "close_source_id"):
            self.assertIn(missing, str(exc))

    def test_a_deeply_nested_document_refuses_instead_of_crashing(self):
        payload = (b'{"schema":"bvh.incidents/v1","incidents":'
                   + b"[" * 100000 + b"]" * 100000 + b"}")
        self.refused_document(payload)


class RecordContent(_Base):
    """S3: nothing is dropped silently; what the table cannot hold is named."""

    def test_unknown_fields_are_listed_in_the_record(self):
        doc = {"schema": "bvh.incidents/v1",
               "incidents": [{"schema": "bvh.incidents/v1", "id": "INC-1",
                              "lane": "s1/a", "target": "t", "status": "open",
                              "opened_at": "t", "rules": [],
                              "reviewer_note": "keep me", "severity": "high"}],
               "extra": 1}
        path = self.tmp / "state" / "incidents.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")
        recorded = migrate.import_json(self.conn, path)
        note = recorded["import_note"]
        self.assertIn("reviewer_note", note["unknown_row_fields"])
        self.assertIn("severity", note["unknown_row_fields"])
        self.assertIn("extra", note["unknown_document_keys"])

    def test_a_closed_row_keeps_its_channel_and_its_role(self):
        rows = [self.row("INC-1", status="closed")]
        recorded = migrate.import_json(self.conn, self.write_source(rows))
        stored = self.conn.execute(
            "SELECT status, close_channel, close_record, close_source_id "
            "FROM incidents WHERE id='INC-1'").fetchone()
        self.assertEqual(tuple(stored),
                         ("closed", "possible", "INC-1 closed by the owner",
                          "C-1"))
        self.assertEqual(recorded["import_note"]["close_roles"],
                         {"INC-1": "owner"})

    def test_two_open_incidents_on_one_pair_are_refused_naming_both(self):
        rows = [self.row("INC-1", rules=("r1",)),
                self.row("INC-2", rules=("r2",))]
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_json(self.conn, self.write_source(rows))
        self.assertEqual(caught.exception.code, "import_open_pair_duplicate")
        self.assertIn("INC-1", str(caught.exception))
        self.assertIn("INC-2", str(caught.exception))
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))
        self.assertEqual(migrate.imports(self.conn), [])

    def test_an_open_and_a_closed_row_on_one_pair_import_in_both_orders(self):
        closed = self.row("INC-2", rules=("r2",), status="closed")
        closed["closed"]["record"] = "INC-2 closed by the owner"
        for label, rows in (("open first", [self.row("INC-1"), closed]),
                            ("closed first", [closed, self.row("INC-1")])):
            with self.subTest(label):
                self.conn.close()
                directory = self.tmp / ("pair-" + label.replace(" ", "-"))
                directory.mkdir()
                db = directory / "control.db"
                self.conn = store.open_store(db, create=True)
                self.addCleanup(self.conn.close)
                path = directory / "incidents.json"
                path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                            "incidents": rows}),
                                encoding="utf-8")
                recorded = migrate.import_json(self.conn, path)
                self.assertEqual((recorded["imported"], recorded["merged"]), (2, 0))
                statuses = sorted(row["status"] for row in self.conn.execute(
                    "SELECT status FROM incidents").fetchall())
                self.assertEqual(statuses, ["closed", "open"])
                self.assertEqual(
                    [row["id"] for row in self.conn.execute(
                        "SELECT id FROM incidents ORDER BY rowid").fetchall()],
                    ["INC-2", "INC-1"])
                self.assertTrue(store.lane_blocked(self.conn, "s1/a"))

    def test_opened_by_reaches_its_column(self):
        rows = [self.row("INC-1")]
        doc = {"schema": "bvh.incidents/v1",
               "incidents": [dict(rows[0], opened_by="governor")]}
        path = self.tmp / "state" / "incidents.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")
        recorded = migrate.import_json(self.conn, path)
        self.assertEqual(self.conn.execute(
            "SELECT opened_by FROM incidents").fetchone()[0], "governor")
        self.assertEqual(recorded["import_note"].get("carried_fields", {}), {})

    def test_the_frozen_index_holds_one_open_row_per_pair(self):
        """The base limit S3 asks about: two open rows for one pair cannot exist."""
        self.conn.execute(
            "INSERT INTO incidents(id, lane, target, rules, status, opened_at) "
            "VALUES('INC-1', 's1/a', 't', '[]', 'open', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO incidents(id, lane, target, rules, status, "
                "opened_at) VALUES('INC-2', 's1/a', 't', '[]', 'open', 't')")


class SourceReadOnce(_Base):
    """S4: the bytes that are parsed are the bytes that are digested."""

    def test_the_source_is_read_once(self):
        first = self.write_source([self.row("INC-1")]).read_bytes()
        other = json.dumps({"schema": "bvh.incidents/v1",
                            "incidents": [self.row("INC-2")]}).encode("utf-8")
        path = self.tmp / "state" / "incidents.json"
        calls = {"n": 0}
        real = Path.read_bytes

        def read_bytes(self_path, *args, **kwargs):
            calls["n"] += 1
            return first if calls["n"] == 1 else other

        with mock.patch.object(Path, "read_bytes", read_bytes):
            recorded = migrate.import_json(self.conn, path)
        self.assertEqual(calls["n"], 1)
        self.assertEqual([row["id"] for row in store.open_incidents(self.conn)],
                         ["INC-1"])
        self.assertEqual(recorded["sha256"],
                         hashlib.sha256(first).hexdigest())
        self.assertEqual(migrate.source_state(self.conn, path), "unchanged")
        self.assertEqual(path.read_bytes(), first)


    def test_an_unreadable_source_is_reported_not_unchanged(self):
        path = self.write_source([self.row("INC-1")])
        migrate.import_json(self.conn, path)
        path.unlink()
        path.mkdir()
        self.assertEqual(migrate.source_state(self.conn, path), "unreadable")


class Atomicity(_Base):
    """S2: every check is inside one BEGIN IMMEDIATE; one import wins."""

    def fresh(self, name, rows):
        directory = self.tmp / name
        directory.mkdir(parents=True, exist_ok=True)
        db = directory / "control.db"
        source = directory / "incidents.json"
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": list(rows)}),
                          encoding="utf-8")
        return db, source

    def test_a_locked_store_refuses_the_import(self):
        db, source = self.fresh("locked", [self.row("INC-1")])
        mine = store.open_store(db, create=True)
        self.addCleanup(mine.close)
        mine.execute("PRAGMA busy_timeout=50")
        other = store.open_store(db)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(store.ImportRefused) as caught:
                migrate.import_json(mine, source)
        finally:
            other.execute("ROLLBACK")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertEqual(caught.exception.code, "lock_held")
        self.assertEqual(store.source(mine), "unmigrated")

    def test_two_imports_at_once_exactly_one_wins(self):
        for label, rows in (("one row", [self.row("INC-1")]), ("empty", [])):
            with self.subTest(label):
                db, source = self.fresh("race-" + label.replace(" ", "-"), rows)
                first = store.open_store(db, create=True)
                self.addCleanup(first.close)
                barrier = threading.Barrier(2)
                results = []

                def run():
                    conn = store.open_store(db)
                    try:
                        barrier.wait(30)
                        results.append(("ok", migrate.import_json(conn, source)))
                    except Exception as exc:  # noqa: BLE001 - the point
                        results.append(("refused", exc))
                    finally:
                        conn.close()

                threads = [threading.Thread(target=run) for _ in (0, 1)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(60)
                ok = [row for row in results if row[0] == "ok"]
                refused = [row for row in results if row[0] == "refused"]
                self.assertEqual(len(ok), 1, results)
                self.assertEqual(len(refused), 1, results)
                self.assertIsInstance(refused[0][1],
                                      (store.ImportAlreadyDone,
                                       store.ImportRefused), results)
                self.assertEqual(first.execute("SELECT COUNT(*) FROM "
                                               "incident_imports"
                                               ).fetchone()[0], 1)
                self.assertEqual(first.execute("SELECT COUNT(*) FROM incidents"
                                               ).fetchone()[0], len(rows))
                self.assertEqual(store.source(first), "control.db")

    CHILD = r'''
import os, sys
sys.path.insert(0, sys.argv[1])
import incidents_store as S, incidents_migrate as M
db, src, kill_at = sys.argv[2], sys.argv[3], int(sys.argv[4])
conn = S.open_store(db, create=True)
seen = [0]
def trace(statement):
    seen[0] += 1
    if seen[0] > kill_at:
        os._exit(9)
conn.set_trace_callback(trace)
try:
    M.import_json(conn)
    print("done")
except BaseException as exc:
    print(type(exc).__name__, getattr(exc, "code", ""))
'''

    def test_a_crash_between_statements_leaves_nothing(self):
        source = self.write_source([self.row("INC-1")])
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
                   TEMP=str(self.tmp), TMP=str(self.tmp))
        seen = {"unmigrated": 0, "control.db": 0}
        for kill_at in range(0, 17):
            with self.subTest(kill_at=kill_at):
                directory = self.tmp / ("crash-%d" % kill_at)
                directory.mkdir(parents=True, exist_ok=True)
                db = directory / "control.db"
                shutil.copyfile(source, directory / "incidents.json")
                subprocess.run(
                    [sys.executable, "-B", "-c", self.CHILD, str(ROOT / "core"),
                     str(db), str(directory / "incidents.json"), str(kill_at)],
                    capture_output=True, text=True, env=env, timeout=120)
                conn = store.open_store(db, create=True)
                self.addCleanup(conn.close)
                state = store.source(conn)
                records = migrate.imports(conn)
                rows = conn.execute("SELECT COUNT(*) FROM incidents"
                                    ).fetchone()[0]
                if state == "unmigrated":
                    self.assertEqual(records, [])
                    self.assertEqual(rows, 0)
                else:
                    self.assertEqual(state, "control.db")
                    self.assertEqual(len(records), 1)
                    self.assertEqual(rows, 1)
                seen[state] += 1
        self.assertGreater(seen["unmigrated"], 0)
        self.assertGreater(seen["control.db"], 0)

    def test_a_source_appearing_after_the_absence_check_is_refused(self):
        real = migrate._require_absent
        state = {"done": False}

        def once(path):
            real(path)
            if not state["done"]:
                state["done"] = True
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_text(json.dumps(
                    {"schema": "bvh.incidents/v1", "incidents": [self.row()]}),
                    encoding="utf-8")

        with mock.patch.object(migrate, "_require_absent", once):
            with self.assertRaises(store.ImportRefused) as caught:
                migrate.import_no_source(self.conn, role="owner", actor="lead",
                                         source_id="C-1")
        self.assertEqual(caught.exception.code, "import_source_present")
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertEqual(migrate.imports(self.conn), [])
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))


class NoSourcePath(_Base):
    """S1: the path is the incidents.json beside the store, derived not supplied."""

    def test_the_path_is_derived_from_the_store(self):
        self.assertEqual(migrate.store_path(self.conn),
                         self.tmp / "state" / "incidents.json")
        recorded = migrate.import_no_source(self.conn, role="owner",
                                            actor="lead", source_id="C-1")
        self.assertEqual(recorded["path"],
                         str(self.tmp / "state" / "incidents.json"))
        self.assertTrue(recorded["import_note"]["derived_path"])
        self.assertEqual(recorded["source"], "no_source")

    def test_another_path_is_refused(self):
        for path in (self.tmp / "state" / "incident.json", "",
                     self.tmp / "elsewhere" / "incidents.json"):
            with self.subTest(path=path):
                with self.assertRaises(store.ImportRefused) as caught:
                    migrate.import_no_source(self.conn, path, role="owner",
                                             actor="lead", source_id="C-1")
                self.assertEqual(caught.exception.code,
                                 "import_path_not_the_store")
        self.assertEqual(store.source(self.conn), "unmigrated")

    def test_a_link_at_the_path_is_refused(self):
        target = self.tmp / "elsewhere"
        target.mkdir()
        link = self.tmp / "state" / "incidents.json"
        self.assertTrue(_make_junction(link, target), "junction not created")
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_no_source(self.conn, role="owner", actor="lead",
                                     source_id="C-1")
        self.assertEqual(caught.exception.code, "import_source_link")
        self.assertEqual(store.source(self.conn), "unmigrated")

    def test_a_dangling_junction_as_the_path_is_refused(self):
        target = self.tmp / "gone"
        target.mkdir()
        link = self.tmp / "state" / "incidents.json"
        self.assertTrue(_make_junction(link, target), "junction not created")
        os.rename(target, self.tmp / "moved")
        self.assertTrue(_is_reparse(link))
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_no_source(self.conn, role="owner", actor="lead",
                                     source_id="C-1")
        self.assertEqual(caught.exception.code, "import_source_link")

    def test_a_source_that_is_a_directory_refuses_both_acts(self):
        path = self.tmp / "state" / "incidents.json"
        path.mkdir()
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_json(self.conn, path)
        self.assertEqual(caught.exception.code, "import_source_invalid")
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_no_source(self.conn, role="owner", actor="lead",
                                     source_id="C-1")
        self.assertEqual(caught.exception.code, "import_source_invalid")

    def test_a_path_elsewhere_is_refused_whatever_it_looks_like(self):
        (self.tmp / "f").write_text("x", encoding="utf-8")
        for path in (self.tmp / "nope" / "incidents.json",
                     self.tmp / "f" / "incidents.json",
                     self.tmp / "other.json"):
            with self.subTest(path=path):
                with self.assertRaises(store.ImportRefused) as caught:
                    migrate.import_json(self.conn, path)
                self.assertEqual(caught.exception.code,
                                 "import_path_not_the_store")
        self.assertEqual(store.source(self.conn), "unmigrated")

    def test_import_json_takes_the_store_beside_the_database(self):
        self.write_source([self.row("INC-1")])
        recorded = migrate.import_json(self.conn)
        self.assertEqual(recorded["path"], str(migrate.store_path(self.conn)))
        self.assertTrue(store.lane_blocked(self.conn, "s1/a"))

    def test_a_parent_junction_is_refused(self):
        real = self.tmp / "real-state"
        real.mkdir()
        link = self.tmp / "joined-state"
        self.assertTrue(_make_junction(link, real), "junction not created")
        conn = store.open_store(link / "control.db", create=True)
        self.addCleanup(conn.close)
        (real / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_json(conn)
        self.assertEqual(caught.exception.code, "import_source_link")

    def test_a_store_with_no_file_cannot_derive_a_path(self):
        conn = contract_suite.memory_connection()
        self.addCleanup(conn.close)
        self.assertIsNone(migrate.store_path(conn))
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_no_source(conn, role="owner", actor="lead",
                                     source_id="C-1")
        self.assertEqual(caught.exception.code, "import_store_unnamed")


class NoSourceRecord(_Base):
    """S1: the owner role, and the identity recorded as only 'possible'."""

    def test_the_owner_role_is_required(self):
        for role in ("agent", "governor", "lead", "", None, 5):
            with self.subTest(role=role):
                with self.assertRaises(store.ImportRefused) as caught:
                    migrate.import_no_source(self.conn, role=role, actor="lead",
                                             source_id="C-1")
                self.assertIn(caught.exception.code,
                              ("owner_role_required", "import_record_incomplete"))
                self.assertEqual(store.source(self.conn), "unmigrated")
                self.assertEqual(migrate.imports(self.conn), [])

    def test_the_record_says_the_identity_is_only_possible(self):
        recorded = migrate.import_no_source(
            self.conn, role="owner", actor="lead", source_id="C-1",
            reason="the machine never had a store")
        note = recorded["import_note"]
        self.assertEqual(note["role"], "owner")
        self.assertEqual(note["actor"], "lead")
        self.assertEqual(note["source_id"], "C-1")
        self.assertEqual(note["channel"], "possible")
        self.assertIn("possible", note["assurance"])
        self.assertIn("never had a store", note["reason"])

    def test_a_reason_that_is_not_text_is_refused(self):
        for reason in (5, b"x", ["x"], {"a": 1}):
            with self.subTest(reason=reason):
                with self.assertRaises(store.ImportRefused) as caught:
                    migrate.import_no_source(self.conn, role="owner",
                                             actor="lead", source_id="C-1",
                                             reason=reason)
                self.assertEqual(caught.exception.code,
                                 "import_record_incomplete")


class CallSiteRace(_Base):
    """Rule 3: an import and a writer at once — the row lands in one store.

    The writer records its hit while holding `control.db`'s write lock, with the
    marker read inside that lock, so either the import carries the row or the row
    goes to `control.db`. Never both, never neither, in any round.
    """

    CHILD = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
mode, state = sys.argv[2], sys.argv[3]
import incidents
import incidents_migrate as M, incidents_store as S
open(os.path.join(state, "ready-%d" % os.getpid()), "w").close()
deadline = time.time() + 20
while time.time() < deadline:
    if len([name for name in os.listdir(state)
            if name.startswith("ready-")]) >= 2:
        break
    time.sleep(0.005)
try:
    if mode == "import":
        conn = S.open_store(state + "/control.db")
        try:
            M.import_json(conn)
        finally:
            conn.close()
        print(json.dumps({"ok": True}))
    else:
        row = incidents.open_incident(state, lane="s1/race", target="raced.txt",
                                      rules=["openai-style-key"])
        print(json.dumps({"ok": True, "id": row["id"]}))
except BaseException as exc:
    print(json.dumps({"ok": False, "type": type(exc).__name__,
                      "text": str(exc)[:200]}))
'''

    def test_an_import_and_an_open_at_once_never_lose_and_never_double(self):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        seen = {"carried": 0, "written": 0}
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                directory = self.tmp / ("race-%d" % attempt)
                directory.mkdir(parents=True, exist_ok=True)
                db = directory / "control.db"
                conn = store.open_store(db, create=True)
                conn.close()
                (directory / "incidents.json").write_text(
                    json.dumps({"schema": "bvh.incidents/v1",
                                "incidents": [self.row("INC-JSON")]}),
                    encoding="utf-8")
                running = [subprocess.Popen(
                    [sys.executable, "-B", "-c", self.CHILD,
                     str(ROOT / "core"), mode, str(directory)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env=env) for mode in ("import", "open")]
                results = []
                for proc in running:
                    stdout, stderr = proc.communicate(timeout=120)
                    lines = [line for line in stdout.splitlines()
                             if line.strip().startswith("{")]
                    results.append(json.loads(lines[-1]) if lines
                                   else {"ok": None, "stderr": stderr[-300:]})
                self.assertTrue(all(one["ok"] for one in results), results)
                conn = store.open_store(db)
                try:
                    marker = store.source(conn)
                    held = [dict(row) for row in conn.execute(
                        "SELECT id FROM incidents WHERE lane='s1/race' "
                        "AND target='raced.txt'")]
                    everything = conn.execute(
                        "SELECT COUNT(*) FROM incidents").fetchone()[0]
                    imported = conn.execute(
                        "SELECT imported FROM incident_imports").fetchone()[0]
                finally:
                    conn.close()
                json_rows = [row for row in json.loads(
                    (directory / "incidents.json").read_text(encoding="utf-8")
                )["incidents"] if row["lane"] == "s1/race"]
                # the import runs to completion in either order, so the store in
                # force is control.db and the writer's row is in it exactly once
                self.assertEqual(marker, "control.db")
                self.assertEqual(len(held), 1, results)
                self.assertEqual(everything, 2)
                if imported == 2:
                    # the import carried the row the writer had just recorded
                    self.assertEqual(len(json_rows), 1)
                    seen["carried"] += 1
                else:
                    # the writer saw the migrated store and wrote there
                    self.assertEqual(imported, 1)
                    self.assertEqual(json_rows, [])
                    seen["written"] += 1
        self.assertEqual(seen["carried"] + seen["written"], 5)

    def test_a_hit_recorded_before_the_import_is_carried_by_it(self):
        """The writer's row is in `incidents.json` when the import reads it."""
        self.write_source([self.row("INC-JSON")])
        state = self.tmp / "state"
        row = incidents.open_incident(state, lane="s1/race",
                                      target="carried.txt",
                                      rules=["openai-style-key"])
        self.assertEqual(store.source(self.conn), "unmigrated")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM incidents"
                                           ).fetchone()[0], 0)
        recorded = migrate.import_json(self.conn)
        self.assertEqual(recorded["imported"], 2)
        self.assertEqual(store.source(self.conn), "control.db")
        held = [one["id"] for one in store.open_incidents(self.conn)
                if one["lane"] == "s1/race"]
        self.assertEqual(held, [row["id"]])


class PairClosed(_Base):
    """The import names a duplicate open pair; `incidents.close` clears it."""

    def test_the_duplicate_pair_is_closed_through_incidents_close_then_imported(self):
        rows = [self.row("INC-1"), self.row("INC-2")]
        path = self.write_source(rows)
        before = path.read_bytes()
        with self.assertRaises(store.ImportRefused) as caught:
            migrate.import_json(self.conn, path)
        self.assertEqual(caught.exception.code, "import_open_pair_duplicate")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(store.source(self.conn), "unmigrated")
        # the owner closes one, in the store that is in force: the JSON file
        closed = incidents.close(self.tmp / "state", "INC-2",
                                 record="the pair is one incident, INC-2",
                                 source_id="owner-comment-1", role="owner")
        self.assertEqual(closed["status"], "closed")
        migrate.import_json(self.conn, path)
        self.assertEqual(store.source(self.conn), "control.db")
        self.assertEqual([row["id"] for row in store.open_incidents(self.conn)],
                         ["INC-1"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM incidents").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
