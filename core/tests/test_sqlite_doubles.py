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
import interfaces as ifc  # noqa: E402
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

    def test_the_sqlite_receipt_store_passes_the_contract(self):
        contract_suite.check_interface(_Inner(), "ReceiptStore",
                                       sqlite_doubles.SqliteReceiptStore(),
                                       expect="implemented")

    def test_the_sqlite_authority_register_passes_the_contract(self):
        contract_suite.check_interface(_Inner(), "AuthorityRegister",
                                       sqlite_doubles.SqliteAuthorityRegister(),
                                       expect="implemented")

    def test_a_register_that_accepts_only_the_registered_script_passes(self):
        """S1: `seed` keeps D-1's registered script, so the suite's own case is
        the registered one and a strict register still passes."""
        class Registered(sqlite_doubles.SqliteAuthorityRegister):
            def record_measurement(self, measurement):
                row = self.connection().execute(
                    "SELECT measurement_script_path, measurement_script_sha256 "
                    "FROM definitional_rulings WHERE id=?",
                    (measurement.definitional_id,)).fetchone()
                if row is not None and (measurement.script_path,
                                        measurement.script_sha256) != tuple(row):
                    raise ifc.InterfaceRefused(
                        "AuthorityRegister", "record_measurement",
                        ifc.MEASUREMENT_UNREGISTERED,
                        measurement.script_path)
                return super().record_measurement(measurement)

        contract_suite.check_interface(_Inner(), "AuthorityRegister",
                                       Registered(), expect="implemented")

    def test_the_seed_and_the_measurement_call_do_not_collide(self):
        """Item 1: `seed` and `record_measurement` on D-1 are two rows, not one."""
        store = sqlite_doubles.SqliteAuthorityRegister()
        contract_suite.seed(store)
        measurement = contract_suite._measurement()
        stored = store.record_measurement(measurement)
        self.assertEqual(stored.measurement_id, measurement.measurement_id)
        rows = store.connection().execute(
            "SELECT COUNT(*) FROM measurements WHERE definitional_id='D-1'"
        ).fetchone()[0]
        self.assertEqual(rows, 2)

    def test_the_suite_runs_twice_in_one_process(self):
        for _round in range(2):
            contract_suite.check_interface(_Inner(), "Ledger",
                                           sqlite_doubles.SqliteLedger())
            contract_suite.check_interface(_Inner(), "LeaseStore",
                                           sqlite_doubles.SqliteLeaseStore())
            contract_suite.check_interface(_Inner(), "ReceiptStore",
                                           sqlite_doubles.SqliteReceiptStore())
            contract_suite.check_interface(
                _Inner(), "AuthorityRegister",
                sqlite_doubles.SqliteAuthorityRegister())

    def test_overdue_reports_stale_leases_and_respects_the_grace(self):
        """D: the double's `overdue` is the fact a sweeper reads, grace included."""
        store = sqlite_doubles.SqliteLeaseStore()
        stale = store.acquire("suite", "stale", "run-1", (), 0, None)
        fresh = store.acquire("worktree", "fresh", "run-1", (), 60, None)
        pages = store.overdue(now=sqlite_doubles.LATER, grace_seconds=0)
        self.assertEqual([page["lease_id"] for page in pages], [stale.lease_id])
        self.assertEqual(pages[0]["page"], "lease_overdue")
        self.assertEqual(pages[0]["overdue_seconds"], 3600)
        # inside the grace the same lease is not yet overdue, and a lease that
        # ends at `now` is not past its end
        self.assertEqual(
            [page["lease_id"] for page in store.overdue(
                now=sqlite_doubles.LATER, grace_seconds=7200)], [])
        self.assertEqual(
            [page["lease_id"] for page in store.overdue(
                now=sqlite_doubles.LATER, grace_seconds=0)
             if page["lease_id"] == fresh.lease_id], [])
        self.assertEqual(fresh.lease_id, store.held("fresh")[0].lease_id)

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
