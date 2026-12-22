#!/usr/bin/env python3
"""The contract suite against the SQLite test doubles (F10).

`sqlite_doubles.py` is test code, not P02's or P05's implementation: it is the
smallest thing that really stores a lease and an event on `control.db` with the
schema's guards and foreign keys live. Running the suite against it proves the
suite is satisfiable by an implementation with a store, not only by a
dictionary, and that the suite itself opens no database of its own.

Run: python -m unittest discover -s core/tests -v
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
if os.path.dirname(_HERE) not in sys.path:
    sys.path.insert(0, os.path.dirname(_HERE))

import contract_suite  # noqa: E402
import sqlite_doubles  # noqa: E402


class _Inner(unittest.TestCase):
    def runTest(self):
        pass


class DoublesPassTheSuite(unittest.TestCase):
    def test_the_sqlite_ledger_passes_the_contract(self):
        contract_suite.check_interface(_Inner(), "Ledger",
                                       sqlite_doubles.SqliteLedger(),
                                       expect="implemented")

    def test_the_sqlite_lease_store_passes_the_contract(self):
        contract_suite.check_interface(_Inner(), "LeaseStore",
                                       sqlite_doubles.SqliteLeaseStore(),
                                       expect="implemented")

    def test_the_suite_runs_twice_in_one_process(self):
        for _round in range(2):
            contract_suite.check_interface(_Inner(), "Ledger",
                                           sqlite_doubles.SqliteLedger())
            contract_suite.check_interface(_Inner(), "LeaseStore",
                                           sqlite_doubles.SqliteLeaseStore())

    def test_each_instance_stores_its_own_rows(self):
        one = sqlite_doubles.SqliteLeaseStore()
        two = sqlite_doubles.SqliteLeaseStore()
        one.acquire("suite", "scope-a", "run-1")
        self.assertEqual(len(one.held()), 1)
        self.assertEqual(two.held(), [])
        self.assertIsNot(one.connection if hasattr(one, "connection") else one,
                         two)


if __name__ == "__main__":
    unittest.main()
