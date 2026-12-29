#!/usr/bin/env python3
"""GOV-5, S2-IF-5: a keyed usage report, a correction, and final rows.

The `usage` table gains `report_key` (one key per scope) and
`corrects_usage_id` (a correction names the row it corrects), and a usage row
is append-only: a measurement is never edited. These tests walk the migration
from version 1, the key, the correction, and every write that would rewrite a
row — on the connection this module opens and on a bare `sqlite3.connect`,
because a trigger, not a pragma, is what refuses it.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(_HERE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import state_schema as schema  # noqa: E402

ROW = ("INSERT INTO usage(id, scope, usage_state, observed%s) "
       "VALUES(?, ?, 'unknown', 0%s)")


class UsageKeysTest(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="bvh-usage-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir,
                                                            ignore_errors=True))
        self.db = self.dir / "control.db"
        self.conn = schema.open_control(self.db, create=True)
        self.addCleanup(self.conn.close)

    def insert(self, usage_id, scope="s", key=None, corrects=None, conn=None):
        columns, marks = "", ""
        values = [usage_id, scope]
        for name, value in (("report_key", key), ("corrects_usage_id", corrects)):
            if value is not None:
                columns += ", " + name
                marks += ", ?"
                values.append(value)
        (conn or self.conn).execute(ROW % (columns, marks), values)

    def test_a_version_one_store_upgrades_with_its_rows(self):
        old = self.dir / "v1.db"
        schema.open_control(old, create=True,
                            migrations=schema.CONTROL_MIGRATIONS[:1]).close()
        conn = sqlite3.connect(str(old))
        conn.execute("INSERT INTO usage(id, scope, usage_state, observed) "
                     "VALUES('U-OLD', 's', 'unknown', 0)")
        conn.commit()
        conn.close()
        before = old.read_bytes()
        result = schema.upgrade_with_copy(old)
        self.addCleanup(lambda: os.path.exists(result.new_path)
                        and os.unlink(result.new_path))
        self.assertEqual((result.version_from, result.version_to),
                         (1, schema.CONTROL_VERSION))
        self.assertEqual(old.read_bytes(), before, "the original was rewritten")
        upgraded = sqlite3.connect(result.new_path)
        self.addCleanup(upgraded.close)
        columns = [row[1] for row in upgraded.execute("PRAGMA table_info(usage)")]
        self.assertIn("report_key", columns)
        self.assertIn("corrects_usage_id", columns)
        self.assertEqual(upgraded.execute("SELECT count(*) FROM usage").fetchone()[0],
                         1, "the upgrade lost a row")
        self.assertEqual(schema.version_of(result.new_path), schema.CONTROL_VERSION)

    def test_a_report_key_is_one_per_scope(self):
        self.insert("U-1", scope="s", key="run:1")
        self.insert("U-2", scope="other", key="run:1")
        self.insert("U-3", scope="s", key=None)
        self.insert("U-4", scope="s", key=None)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("U-5", scope="s", key="run:1")

    def test_a_correction_names_a_row_that_exists(self):
        self.insert("U-1", scope="s", key="run:1")
        self.insert("U-2", scope="s", key="run:2", corrects="U-1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("U-3", scope="s", key="run:3", corrects="no-such-row")

    def test_a_usage_row_is_append_only(self):
        self.insert("U-1", scope="s", key="run:1")
        self.assertRewriteRefused(self.conn)

    def test_a_bare_connection_refuses_the_same_writes(self):
        self.insert("U-1", scope="s", key="run:1")
        bare = sqlite3.connect(str(self.db))
        self.addCleanup(bare.close)
        self.assertRewriteRefused(bare)

    def test_the_trigger_refuses_a_correction_that_names_no_row(self):
        """With the foreign key off, the trigger is what refuses it."""
        bare = sqlite3.connect(str(self.db))
        self.addCleanup(bare.close)
        bare.execute("PRAGMA foreign_keys=OFF")
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            self.insert("U-2", scope="s", key="run:2", corrects="no-such-row",
                        conn=bare)
        self.assertIn("usage_correction_missing", str(caught.exception))

    def test_the_foreign_key_refuses_a_correction_too(self):
        """With the trigger gone, the key refuses it."""
        bare = sqlite3.connect(str(self.db))
        self.addCleanup(bare.close)
        bare.execute("PRAGMA foreign_keys=ON")
        bare.execute("DROP TRIGGER usage_correction_exists")
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            self.insert("U-2", scope="s", key="run:2", corrects="no-such-row",
                        conn=bare)
        self.assertIn("FOREIGN KEY", str(caught.exception))

    def test_the_unique_index_refuses_a_reused_key(self):
        """With the key trigger gone, the index refuses it."""
        bare = sqlite3.connect(str(self.db))
        self.addCleanup(bare.close)
        bare.execute("DROP TRIGGER usage_no_reused_report_key")
        self.insert("U-1", scope="s", key="run:1", conn=bare)
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            self.insert("U-2", scope="s", key="run:1", conn=bare)
        self.assertIn("UNIQUE", str(caught.exception))

    def test_objects_naming_usage_returns_the_table_with_its_new_columns(self):
        """The output runs in order: the create, the two ALTERs, then the guards."""
        statements = schema.objects_naming("usage")
        text = "\n".join(statements)
        for column in ("report_key", "corrects_usage_id"):
            self.assertIn(column, text, f"objects_naming('usage') lost {column}")
        self.assertTrue(statements[0].lstrip().upper().startswith("CREATE TABLE"))
        self.assertTrue(statements[1].lstrip().upper().startswith("ALTER TABLE"))
        self.assertTrue(statements[2].lstrip().upper().startswith("ALTER TABLE"))
        replayed = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(replayed.close)
        replayed.execute("PRAGMA foreign_keys=ON")
        for statement in statements:
            replayed.execute(statement)
        columns = [row[1] for row in replayed.execute("PRAGMA table_info(usage)")]
        for column in ("report_key", "corrects_usage_id"):
            self.assertIn(column, columns)

    def assertRewriteRefused(self, conn):
        statements = (
            ("UPDATE", "UPDATE usage SET scope='t' WHERE id='U-1'"),
            ("DELETE", "DELETE FROM usage WHERE id='U-1'"),
            ("INSERT OR REPLACE",
             "INSERT OR REPLACE INTO usage(id, scope, usage_state, observed) "
             "VALUES('U-1', 's', 'unknown', 0)"),
            ("UPSERT",
             "INSERT INTO usage(id, scope, usage_state, observed) "
             "VALUES('U-1', 's', 'unknown', 0) "
             "ON CONFLICT(id) DO UPDATE SET scope='t'"),
            ("INSERT OR REPLACE on the key",
             "INSERT OR REPLACE INTO usage(id, scope, usage_state, observed, "
             "report_key) VALUES('U-9', 's', 'unknown', 0, 'run:1')"),
        )
        for label, sql in statements:
            with self.subTest(write=label, connection=type(conn).__name__):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql)
        self.assertEqual(conn.execute("SELECT scope FROM usage WHERE id='U-1'")
                         .fetchone()[0], "s", "a refused write changed the row")


if __name__ == "__main__":
    unittest.main()
