#!/usr/bin/env python3
"""GOV-5: a seat pass that names no model starts nothing, through the real tick.

The reviewer's row (lanes/s1/recut-rc-2.md, GOV-5#2) said the pinned assertion
called `seats.write` with an edited record *after* a successful preflight, so it
never showed the start path refusing a seat with no recorded model. This node
registers a seat seam that answers a pass and names no model (the shape the
clause calls "no recorded model") and runs the real `Governor.tick()`: the
dispatch refuses that target, names the missing model, and starts no lane.

Run: python -m unittest test_proof2_seat_model -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402


class NoModel(GovCase):
    def test_a_seat_pass_with_no_model_records_nothing_and_starts_nothing(self):
        import gov
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {
                         "ok": True, "model": None, "state": "passed",
                         "reason": "a pass that names no model",
                         "lock": "checked" if lock is not None else "none",
                         "observed": bool(observed)})
        governor = self.governor(seats=False)
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        self.assertEqual(self.host(governor).sessions, {},
                         "a lane started under a seat that names no model")
        (one,) = [row for row in body["refused"] if row["target"] == "t-1"]
        self.assertEqual(one["code"], ifc.ARGUMENT_MISSING, one)
        self.assertIn("no model recorded for the seat", one["detail"], one)


if __name__ == "__main__":
    unittest.main()
