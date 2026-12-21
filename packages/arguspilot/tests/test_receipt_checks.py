"""The ported receipt checks answer through the shipped validator and its CLI."""
import sys
import unittest
from pathlib import Path

from _support import PKG, import_package, run_module

import_package()
sys.path.insert(0, str(PKG / "receipts"))
import validate_receipt  # noqa: E402


class ReceiptEntryPoints(unittest.TestCase):
    def test_validate_receipt_selftest_entry_point(self):
        r = run_module("receipts/validate_receipt.py", "--selftest")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out[-2000:])
        self.assertIn("validate_receipt selftest: PASS", out)

    def test_an_unreadable_receipt_path_is_a_structured_refusal(self):
        r = run_module("receipts/validate_receipt.py", "no-such-receipt.json")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("receipt_unreadable", r.stdout)


class ReceiptChecks(unittest.TestCase):
    def test_a_minimal_forged_receipt_is_invalid(self):
        v = validate_receipt.validate({"ticket": "PROJ-999"})
        self.assertEqual(v["status"], "INVALID")
        self.assertTrue(v["errors"])

    def test_a_receipt_that_is_not_an_object_is_invalid(self):
        v = validate_receipt.validate(["not", "a", "receipt"])
        self.assertEqual(v["status"], "INVALID")

    def test_expected_ticket_binding_refuses_a_foreign_ticket(self):
        v = validate_receipt.validate({"ticket": "PROJ-999", "branch": "PROJ-999-x"},
                                      expected_ticket="PROJ-494")
        self.assertEqual(v["status"], "INVALID")


if __name__ == "__main__":
    unittest.main()
