#!/usr/bin/env python3
"""One short case per refusal code the merged packages raise but no test named.

Each case calls the module's own public function (never a private helper) and
asserts the code it refuses with. The files of the packages that ship the code
stay unchanged; this file is the register's evidence that the row it owes names
a test. Codes no caller can reach are listed in `test_control_codes.py`'s
UNREACHABLE, with the line and the reason.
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

import backup  # noqa: E402
import definitional  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import resume  # noqa: E402
import session_import  # noqa: E402
import state_schema as schema  # noqa: E402
from test_definitional import Base as DefinitionalFixture  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-refusal-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def code_of(self, call, *args, **kwargs):
        """The refusal code the module raises; a traceback is a failure here."""
        with self.assertRaises(Exception) as caught:
            call(*args, **kwargs)
        code = getattr(caught.exception, "code", None)
        self.assertIsInstance(code, str,
                              "not a refusal but %r" % (caught.exception,))
        return code

    def store(self, name="control.db"):
        path = self.tmp / name
        conn = schema.open_control(path, create=True)
        conn.close()
        return path


class Backup(_Base):
    """core/backup.py: the six codes no test in #167 named."""

    def register_store(self):
        conn = schema.open_control(self.tmp / "control.db", create=True)
        self.addCleanup(conn.close)
        ledger = ledger_module.Ledger(conn=conn)
        record = grant_register.AuthorityRegister(ledger)
        return ledger, conn

    def test_restore_from_a_missing_backup_is_store_missing(self):
        self.assertEqual(
            self.code_of(backup.restore, self.tmp / "absent.db", self.tmp / "t.db"),
            "store_missing")

    def test_restore_without_its_record_is_record_missing(self):
        record, _conn = self.register_store()
        dest = self.tmp / "copy.db"
        backup.take(record, dest)
        backup._record_path(dest).unlink()
        self.assertEqual(self.code_of(backup.restore, dest, self.tmp / "restored.db"),
                         "record_missing")

    def test_a_record_that_is_not_json_is_record_unreadable(self):
        dest = self.tmp / "copy.db"
        dest.write_bytes(b"not a database")
        backup._record_path(dest).write_text("{not json", encoding="utf-8")
        self.assertEqual(self.code_of(backup.restore, dest, self.tmp / "t.db"),
                         "record_unreadable")

    def test_a_second_backup_with_one_id_is_duplicate_event(self):
        record, _conn = self.register_store()
        backup.take(record, self.tmp / "one.db", backup_id="dup-1")
        self.assertEqual(
            self.code_of(backup.take, record, self.tmp / "two.db", backup_id="dup-1"),
            ifc.DUPLICATE_EVENT)

    def test_a_source_that_cannot_be_copied_is_backup_failed(self):
        class Cursor:
            in_transaction = False

            def fetchall(self):
                return []

            def fetchone(self):
                return None

        class Refuses:
            in_transaction = False

            def execute(self, *arguments):
                return Cursor()

            def backup(self, target):
                raise sqlite3.Error("seeded: the source cannot be copied")

            def close(self):
                pass

        class Store:
            def __init__(self):
                self.source = Refuses()

            def connection(self):
                return self.source

            def chain_head(self, conn):
                return 0, "0" * 64

        self.assertEqual(self.code_of(backup.take, Store(), self.tmp / "x.db"),
                         "backup_failed")

    def test_a_table_that_is_not_there_is_schema_incomplete(self):
        conn = schema.open_control(self.tmp / "control.db", create=True)
        self.addCleanup(conn.close)
        self.assertEqual(self.code_of(backup.rebuild_table, conn, "no_such_table"),
                         "schema_incomplete")


class Definitional(DefinitionalFixture):
    """core/definitional.py: the two codes #169 raised but no test there named.

    The fixture is that file's own (one store, one throwaway git repository for
    the whole process), so these two cases cost nothing a run does not already
    pay for the definitional suite.
    """

    def test_a_ruling_closed_by_another_writer_is_illegal_transition(self):
        """The closing UPDATE lands on no open row: a real trigger ignores it."""
        self.register_ruling(condition=None)
        self.runner_row(self.dd(), 1, {"long": 1, "short": 2})
        conn = self.register.connection()
        conn.execute(
            "CREATE TRIGGER raced_%s BEFORE UPDATE ON definitional_rulings "
            "WHEN OLD.id = '%s' BEGIN SELECT RAISE(IGNORE); END"
            % (self._prefix, self.dd()))
        self.addCleanup(conn.execute,
                        "DROP TRIGGER IF EXISTS raced_%s" % self._prefix)
        self.assertRefused(ifc.ILLEGAL_TRANSITION,
                           self.register.decide_definitional, self.dd(), "long",
                           "github:comment:1")

    def test_a_measure_on_a_store_with_no_path_is_lease_invalid(self):
        self.register_ruling(condition=None)

        class NoPath:
            path = None

        class NoPathRegister:
            """The register's ledger has no file, so no lease can be taken."""

            def __init__(self, inner):
                self._inner = inner
                self.ledger = NoPath()

            def __getattr__(self, name):
                return getattr(self._inner, name)

        runner = definitional.Definitional(NoPathRegister(self.register),
                                          repo=self.repo, root=self.tmp)
        self.assertRefused(ifc.LEASE_INVALID, runner.measure, self.dd())


class Resume(_Base):
    def test_a_resume_for_an_unknown_session_is_argument_missing(self):
        conn = schema.open_control(self.tmp / "control.db", create=True)
        self.addCleanup(conn.close)
        self.assertEqual(
            self.code_of(resume.build, conn, session_sid="no-such-session"),
            ifc.ARGUMENT_MISSING)


class SessionImport(_Base):
    def test_a_reader_that_is_not_callable_is_argument_missing(self):
        conn = schema.open_control(self.tmp / "control.db", create=True)
        self.addCleanup(conn.close)
        self.assertEqual(
            self.code_of(session_import.import_bootstrap, conn, [], None),
            ifc.ARGUMENT_MISSING)

    def test_an_entry_that_is_not_an_object_is_request_invalid(self):
        conn = schema.open_control(self.tmp / "control.db", create=True)
        self.addCleanup(conn.close)
        self.assertEqual(
            self.code_of(session_import.import_bootstrap, conn, ["not an object"],
                         lambda host_id: {}),
            ifc.REQUEST_INVALID)


if __name__ == "__main__":
    unittest.main()
