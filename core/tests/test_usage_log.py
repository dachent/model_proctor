#!/usr/bin/env python3
"""core/usage_log.py: usage as reported (GOV-5; plan 5.1 R076/I11 row).

One rule the table and this test both carry: a missing reading is **UNKNOWN**,
never a zero. The store is a `control.db` under a temporary directory; nothing
touches a real governor root or the network.

Run: python -m unittest core.tests.test_usage_log -v
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import state_schema  # noqa: E402
import usage_log  # noqa: E402


def force_remove(path):
    import shutil
    try:
        shutil.rmtree(str(path), ignore_errors=False)
    except OSError:
        shutil.rmtree(str(path), ignore_errors=True)


class Clock:
    def __init__(self, start=(2026, 12, 21, 0, 0, 0)):
        self.now = datetime(*start, tzinfo=timezone.utc)

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, minutes=0):
        self.now += timedelta(minutes=minutes)


class UsageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usage-log-"))
        self.addCleanup(force_remove, self.tmp)
        self.db = self.tmp / "control.db"
        self.clock = Clock()
        self.log = usage_log.UsageLog(self.db, create=True, clock=self.clock)
        self.addCleanup(self.log.close)

    def conn(self):
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        return conn


class Unknown(UsageCase):
    def test_a_missing_reading_is_unknown_not_zero(self):
        record = self.log.record_missing("turn", "the host reported nothing")
        self.assertEqual(record.usage_state, "unknown")
        self.assertIsNone(record.input_tokens)
        self.assertIsNone(record.output_tokens)
        self.assertIsNone(record.credit_remaining)
        self.assertIsNone(record.reported_at)
        self.assertEqual(record.observed, 0)
        row = self.conn().execute(
            "SELECT typeof(input_tokens), typeof(output_tokens), "
            "typeof(credit_remaining), usage_state, observed, source "
            "FROM usage WHERE id=?", (record.usage_id,)).fetchone()
        self.assertEqual(tuple(row),
                         ("null", "null", "null", "unknown", 0,
                          "the host reported nothing"))

    def test_a_bare_record_with_no_number_is_unknown_too(self):
        record = self.log.record("turn", session_id="sess-a")
        self.assertEqual(record.usage_state, "unknown")
        row = self.conn().execute(
            "SELECT input_tokens IS NULL, output_tokens IS NULL, observed "
            "FROM usage WHERE id=?", (record.usage_id,)).fetchone()
        self.assertEqual(tuple(row), (1, 1, 0))

    def test_unknown_never_becomes_zero_after_a_later_report(self):
        first = self.log.record_missing("turn", "no reading")
        second = self.log.record("turn", input_tokens=12, output_tokens=3)
        rows = self.log.for_scope("turn")
        self.assertEqual([row.usage_state for row in rows],
                         ["unknown", "reported"])
        self.assertIsNone(self.log.read(first.usage_id).input_tokens)
        self.assertEqual(self.log.read(second.usage_id).input_tokens, 12)


class Reported(UsageCase):
    def test_a_reported_reading_keeps_its_numbers(self):
        record = self.log.record("turn", session_id="sess-a", lane="lane-a",
                                 model="a-model", route="a-route",
                                 input_tokens=120, output_tokens=30,
                                 source="host")
        self.assertEqual(record.usage_state, "reported")
        self.assertEqual(record.input_tokens, 120)
        self.assertEqual(record.output_tokens, 30)
        self.assertEqual(record.reported_at, self.clock())
        self.assertEqual(record.observed, 1)
        row = self.conn().execute(
            "SELECT usage_state, reported_at, typeof(input_tokens) "
            "FROM usage WHERE id=?", (record.usage_id,)).fetchone()
        self.assertEqual(tuple(row),
                         ("reported", self.clock(), "integer"))

    def test_a_reported_zero_is_a_zero(self):
        record = self.log.record("turn", input_tokens=0)
        self.assertEqual(record.usage_state, "reported")
        self.assertEqual(record.input_tokens, 0)

    def test_a_reported_credit_alone_is_reported(self):
        record = self.log.record("turn", credit_remaining="12.5")
        self.assertEqual(record.usage_state, "reported")
        self.assertEqual(record.credit_remaining, "12.5")
        self.assertIsNone(record.input_tokens)

    def test_rows_come_back_in_report_order(self):
        first = self.log.record("turn", input_tokens=1)
        self.clock.advance(minutes=1)
        second = self.log.record("turn", input_tokens=2)
        self.assertEqual([row.usage_id for row in self.log.for_scope("turn")],
                         [first.usage_id, second.usage_id])
        self.assertEqual(self.log.for_scope("another"), [])


class Refused(UsageCase):
    def test_a_negative_or_string_or_bool_number_is_refused(self):
        for bad in ({"input_tokens": -1}, {"output_tokens": "12"},
                    {"input_tokens": True}, {"input_tokens": 1.5}):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.log.record("turn", **bad)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM usage").fetchone()[0], 0)

    def test_a_credit_that_is_not_a_number_is_refused(self):
        for bad in ("unknown", "", "12 credits", -3):
            with self.subTest(bad=bad):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.log.record("turn", credit_remaining=bad)
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_a_missing_scope_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.record("")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_bad_time_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.record("turn", input_tokens=1, reported_at="yesterday")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_a_busy_store_is_lock_held(self):
        log = usage_log.UsageLog(self.db, clock=self.clock, busy_timeout_ms=100)
        self.addCleanup(log.close)
        other = self.conn()
        other.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                log.record("turn", input_tokens=1)
            self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        finally:
            other.execute("ROLLBACK")

    def test_an_absent_row_is_usage_unknown(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.read("usage-nothing")
        self.assertEqual(caught.exception.code, ifc.USAGE_UNKNOWN)

    def test_a_closed_log_refuses(self):
        self.log.close()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.record("turn", input_tokens=1)
        self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_number_above_sixty_three_bits_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.record("turn", input_tokens=2 ** 63)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM usage").fetchone()[0], 0)

    def test_a_corrupt_store_refuses(self):
        broken = self.tmp / "broken.db"
        broken.write_bytes(b"this is not a database" * 64)
        with self.assertRaises(state_schema.SchemaRefused):
            usage_log.UsageLog(broken, clock=self.clock)

    def test_a_malformed_read_is_a_schema_refusal(self):
        import sqlite3
        self.log.record("turn", input_tokens=1)
        real = self.log._conn

        class Malformed:
            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, statement, *args):
                if statement.startswith("SELECT"):
                    raise sqlite3.DatabaseError("database disk image is "
                                                "malformed")
                return real.execute(statement, *args)

        self.log._conn = Malformed()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.total("turn")
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_a_read_only_write_refuses_and_the_next_write_works(self):
        self.log._conn.execute("PRAGMA query_only=1")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.log.record("turn", input_tokens=1)
            self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        finally:
            self.log._conn.execute("PRAGMA query_only=0")
        self.log.record("turn", input_tokens=2)
        self.assertEqual(self.log.total("turn").input_tokens, 2)

    def test_a_failed_commit_rolls_back_and_the_next_write_works(self):
        real = self.log._conn

        class CommitFails:
            failures = 1

            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, statement, *args):
                if statement == "COMMIT" and CommitFails.failures:
                    CommitFails.failures -= 1
                    raise __import__("sqlite3").OperationalError(
                        "database is locked")
                return real.execute(statement, *args)

        self.log._conn = CommitFails()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.record("turn", input_tokens=1)
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.log.record("turn", input_tokens=2)
        self.assertEqual(real.execute(
            "SELECT COUNT(*) FROM usage").fetchone()[0], 1)


class Key(UsageCase):
    def test_a_report_key_is_refused_and_the_missing_columns_are_named(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.log.record("turn", input_tokens=1, report_key="sess-1/turn-4")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        for name in usage_log.MISSING_KEY_COLUMNS:
            self.assertIn(name, caught.exception.detail)
        with self.assertRaises(ifc.InterfaceRefused):
            self.log.record("turn", input_tokens=1, corrects="usage-other")
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM usage").fetchone()[0], 0)

    def test_a_total_counts_each_missing_column(self):
        self.log.record("part", output_tokens=5)
        partial = self.log.total("part")
        self.assertEqual(partial.output_tokens, 5)
        self.assertEqual(partial.input_unknown, 1)
        self.assertEqual(partial.output_unknown, 0)
        self.assertEqual(partial.credit_unknown, 1)
        self.log.record("credit", credit_remaining="3")
        credit = self.log.total("credit")
        self.assertEqual(credit.input_unknown, 1)
        self.assertEqual(credit.output_unknown, 1)
        self.assertEqual(credit.credit_unknown, 0)

    def test_a_total_excludes_and_counts_the_unknown_rows(self):
        self.log.record("turn", input_tokens=10, output_tokens=2)
        self.log.record_missing("turn", "the host reported nothing")
        self.log.record("turn", input_tokens=5)
        total = self.log.total("turn")
        self.assertEqual(total.input_tokens, 15)
        self.assertEqual(total.output_tokens, 2)
        self.assertEqual(total.rows, 3)
        self.assertEqual(total.reported_rows, 2)
        self.assertEqual(total.unknown_rows, 1)
        self.assertEqual(total.input_unknown, 1)
        self.assertEqual(total.output_unknown, 2)
        self.assertEqual(total.credit_unknown, 3)
        self.assertEqual(total.keyed_rows, 0)
        self.assertEqual(total.as_dict()["unknown_rows"], 1)


if __name__ == "__main__":
    unittest.main()
