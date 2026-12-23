#!/usr/bin/env python3
"""P01: the bootstrap session list (SES-1 R21), with invented ids only.

Run: python -m unittest discover -s core/tests -v
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import session_import  # noqa: E402
import state_schema as schema  # noqa: E402


class Host:
    """A host that has the ids it was given, and answers by id."""

    def __init__(self, present):
        self.present = dict(present)
        self.asked = []

    def __call__(self, host_session_id):
        self.asked.append(host_session_id)
        if host_session_id not in self.present:
            raise LookupError("the host has no session " + host_session_id)
        return {"session_id": host_session_id,
                "name": self.present[host_session_id]}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p01-sessions-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = schema.open_control(self.tmp / "control.db", create=True)
        self.addCleanup(self.conn.close)

    def rows(self):
        return [dict(one) for one in self.conn.execute(
            "SELECT * FROM sessions ORDER BY sid").fetchall()]


class Bootstrap(_Base):
    def test_every_id_is_read_back_and_named_when_missing(self):
        entries = [
            {"name": ">> s1/ledger", "host_session_id": "hs-lane-1",
             "bootstrap_line": 1},
            {"name": ">> s1/ledger", "host_session_id": "hs-child-1",
             "bootstrap_line": 2},
            {"name": ">> s1/state", "host_session_id": "hs-gone",
             "bootstrap_line": 3},
        ]
        host = Host({"hs-lane-1": ">> s1/ledger",
                     "hs-child-1": ">> s1/ledger"})
        result = session_import.import_bootstrap(self.conn, entries, host)
        self.assertEqual([one["sid"] for one in result["imported"]],
                         ["hs-lane-1", "hs-child-1"])
        self.assertEqual([one["host_session_id"] for one in result["unreadable"]],
                         ["hs-gone"])
        self.assertEqual(host.asked,
                         ["hs-lane-1", "hs-child-1", "hs-gone"])
        rows = self.rows()
        self.assertEqual([row["sid"] for row in rows],
                         ["hs-child-1", "hs-lane-1"])
        self.assertEqual({row["name"] for row in rows}, {">> s1/ledger"})
        self.assertEqual({(row["sprint"], row["lane"]) for row in rows},
                         {("s1", "ledger")})
        self.assertEqual({row["state"] for row in rows}, {"imported"})

    def test_a_name_the_host_spells_otherwise_is_named(self):
        entries = [{"name": ">> s1/ledger", "host_session_id": "hs-1"}]
        result = session_import.import_bootstrap(
            self.conn, entries, Host({"hs-1": ">> s1/other"}))
        self.assertEqual(result["imported"], [])
        self.assertIn("the host calls it", result["unreadable"][0]["why"])
        self.assertEqual(self.rows(), [])

    def test_a_child_and_a_grandchild_import_on_the_parent_lane(self):
        entries = [{"name": ">> s1/a", "host_session_id": "hs-1"},
                   {"name": ">> >> s1/a", "host_session_id": "hs-2"},
                   {"name": ">> >> >> s1/a", "host_session_id": "hs-3"}]
        names = {one["host_session_id"]: one["name"] for one in entries}
        result = session_import.import_bootstrap(
            self.conn, entries,
            lambda i: {"session_id": i, "name": names[i]})
        self.assertEqual(len(result["imported"]), 3)
        rows = self.rows()
        self.assertEqual({(row["sprint"], row["lane"]) for row in rows},
                         {("s1", "a")})

    def test_imported_at_is_utc(self):
        import grant_register
        session_import.import_bootstrap(
            self.conn, [{"name": ">> s1/a", "host_session_id": "hs-a"}],
            lambda i: {"session_id": i, "name": ">> s1/a"})
        stamp = self.rows()[0]["imported_at"]
        self.assertRegex(stamp, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertLess(abs(int(stamp[11:13])
                            - int(grant_register.utc_now()[11:13])), 2)

    def test_a_repeated_list_is_skipped_not_refused(self):
        entries = [{"name": ">> s1/a", "host_session_id": "hs-a"}]
        reader = Host({"hs-a": ">> s1/a"})
        first = session_import.import_bootstrap(self.conn, entries, reader)
        self.assertEqual(len(first["imported"]), 1)
        again = session_import.import_bootstrap(self.conn, entries, reader)
        self.assertEqual(again["imported"], [])
        self.assertEqual(again["skipped"][0]["sid"], "hs-a")
        self.assertEqual(len(self.rows()), 1)

    def test_a_host_that_gives_no_name_reads_name_not_checked(self):
        session_import.import_bootstrap(
            self.conn, [{"name": ">> s1/a", "host_session_id": "hs-a"}],
            lambda i: {"session_id": i})
        self.assertEqual(self.rows()[0]["read_back"], "name not checked")

    def test_a_name_alone_is_never_a_key(self):
        entries = [{"name": ">> s1/a", "host_session_id": "hs-a"},
                   {"name": ">> s1/a", "host_session_id": "hs-b"}]
        result = session_import.import_bootstrap(
            self.conn, entries, Host({"hs-a": ">> s1/a", "hs-b": ">> s1/a"}))
        self.assertEqual(len(result["imported"]), 2)
        self.assertEqual(len(self.rows()), 2)

    def test_an_id_listed_twice_is_refused(self):
        entries = [{"name": ">> s1/a", "host_session_id": "hs-a"},
                   {"name": ">> s1/b", "host_session_id": "hs-a"}]
        with self.assertRaises(session_import.ImportRefused) as caught:
            session_import.import_bootstrap(
                self.conn, entries, Host({"hs-a": ">> s1/a"}))
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)

    def test_a_reader_that_fails_is_named_not_empty(self):
        class Broken:
            def __call__(self, host_session_id):
                raise OSError("the host refused the read")

        result = session_import.import_bootstrap(
            self.conn, [{"name": ">> s1/a", "host_session_id": "hs-a"}],
            Broken())
        self.assertEqual(result["imported"], [])
        self.assertIn("OSError", result["unreadable"][0]["why"])
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
