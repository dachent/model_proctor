#!/usr/bin/env python3
"""STO-1#11: free space at the 50 GB floor pauses dispatch in one tick.

The plan's number is 50 GB (row R9: "free space below 50 GB floor pauses
dispatch in one tick"), and it is written here as bytes -- 53687091200 -- never
read from the product's own constant, so a floor that moved would red this node
instead of moving the assertion with it. The two readings are one byte apart:
at the floor the tick starts nothing, one byte above it the same tick starts the
same target, so the pause is the floor's term and no other.

The reading enters through the seam the shipped tick reads its machine at
(`gov/tick.py::reading_now`); the store, the meter, the adapters and the tick
are the shipped ones (gov_kit).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_caps.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import tick  # noqa: E402

FLOOR_BYTES = 53687091200          # 50 GB, the plan's floor, written as a number
ONE_ABOVE = FLOOR_BYTES + 1        # still less than one 1.5 GB lease
ONE_LEASE_ABOVE = FLOOR_BYTES + 1610612736   # 1.5 GB above the floor


class Floor(GovCase):
    """The floor's own bytes, read by the real tick."""

    def run_with(self, free_bytes):
        governor = self.governor()
        original = tick.reading_now

        def reading(*_args, **_kwargs):
            return gov_kit.reading(free_bytes=free_bytes, provider_in_flight=0,
                                   provider_input_tokens=0)

        tick.reading_now = reading
        try:
            return governor, self.tick(governor)
        finally:
            tick.reading_now = original

    def terms(self, report):
        return [row.get("term") for row in report.dispatch["pause"]["reasons"]]

    def test_free_space_at_the_floor_pauses_dispatch_in_that_tick(self):
        governor, report = self.run_with(FLOOR_BYTES)
        self.assertEqual(report.dispatch["state"], "paused", report.dispatch)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertIn("disk_floor", self.terms(report), report.dispatch["pause"])
        self.assertEqual(self.host(governor).sessions, {},
                         "a paused tick opened no session")

    def test_free_space_below_the_floor_pauses_dispatch_in_that_tick(self):
        _governor, report = self.run_with(FLOOR_BYTES - 1)
        self.assertEqual(report.dispatch["state"], "paused", report.dispatch)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertIn("disk_floor", self.terms(report), report.dispatch["pause"])

    def test_one_byte_above_the_floor_is_not_the_floor(self):
        _governor, report = self.run_with(ONE_ABOVE)
        self.assertNotEqual(report.dispatch["state"], "paused", report.dispatch)
        self.assertNotIn("disk_floor", self.terms(report),
                         report.dispatch["pause"])

    def test_one_lease_above_the_floor_starts_the_same_target(self):
        _governor, report = self.run_with(ONE_LEASE_ABOVE)
        self.assertNotEqual(report.dispatch["state"], "paused", report.dispatch)
        self.assertNotIn("disk_floor", self.terms(report),
                         report.dispatch["pause"])
        self.assertEqual([row["target"] for row in report.dispatch["started"]],
                         ["t-1"], report.dispatch)


if __name__ == "__main__":
    unittest.main()
