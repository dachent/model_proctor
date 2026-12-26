#!/usr/bin/env python3
"""S11f's second class in the per-id table: a host receipt (WIRE/S11f-A).

The plan's S11f row gives every in-scope AT three outcomes — *green in the final
run*, *host receipt* (with its run, the revision it ran on and the later changes
that void it) and *deferred live* (3.8) — and the per-id #121 table the same
shape plus the D-11 drop and the 2026-12-04 supersession. The table accepted the
last four and not a receipt, so four ids whose only honest outcome is a host
record (the S0 baseline record and its per-step rows) stood as gaps.

A receipt is now a disposition like the others and must name what ran, on which
revision, and what voids it: a receipt with none of the three is refused by name,
so the class cannot be used as a place to hide an id.

Run: python -m unittest discover -s core/tests -p "test_traceability_receipt.py" -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
for _path in (_ROOT / "core", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import traceability_report as report  # noqa: E402

RECEIPT = {"ids": "R999", "kind": "receipt", "receipt": "a host run",
           "step": "S0", "revision": "run 1 on rev a",
           "voided_by": ["scripts/count_tests.py"]}


class Receipts(unittest.TestCase):
    def _load(self, rows):
        folder = Path(tempfile.mkdtemp(prefix="s11f-receipt-"))
        path = folder / "dispositions.json"
        path.write_text(json.dumps({"dispositions": rows}), encoding="utf-8")
        self.addCleanup(lambda: None)
        return report.load_dispositions(path)

    def test_a_receipt_is_accepted_and_names_its_run_and_voiding_change(self):
        out = self._load([RECEIPT])
        self.assertEqual(out["R999"]["kind"], "receipt")
        line = report._receipt_detail(out["R999"])
        self.assertIn("a host run", line)
        self.assertIn("S0", line)
        self.assertIn("run 1 on rev a", line)
        self.assertIn("count_tests.py", line)

    def test_a_receipt_without_a_run_revision_or_voiding_change_is_refused(self):
        for missing in ("receipt", "step", "revision", "voided_by"):
            with self.subTest(missing=missing):
                row = dict(RECEIPT)
                row.pop(missing)
                with self.assertRaises(report.ReportRefused) as caught:
                    self._load([row])
                self.assertIn(missing, str(caught.exception.detail))

    def test_the_four_baseline_ids_are_receipts_not_gaps(self):
        path = _ROOT / "docs" / "traceability" / "issue121-dispositions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = {one["ids"]: one for one in data["dispositions"]}
        for one in ("R089", "R102", "AC15", "AC16"):
            self.assertEqual(rows[one]["kind"], "receipt", one)
            for field_name in ("receipt", "step", "revision", "voided_by"):
                self.assertTrue(rows[one].get(field_name), (one, field_name))

    def test_no_committed_disposition_is_a_gap(self):
        path = _ROOT / "docs" / "traceability" / "issue121-dispositions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        left = [one["ids"] for one in data["dispositions"]
                if one.get("kind") == "gap"]
        self.assertEqual(left, [],
                         "an id still has no outcome: %s" % (left,))


if __name__ == "__main__":
    unittest.main()
