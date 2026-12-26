#!/usr/bin/env python3
"""T8-C item 1 — CTL-6: only a calibrated gate blocks.

The plan's row: "Only owner-ruled, calibrated gates block. R9: a local check of an
external-platform artifact counts as calibrated only after it rejects every sample
the platform's own validator rejected, and the platform validator has accepted the
artifact it passes."

`core/gate_calibration.require_blocking` had no caller, so an uncalibrated barrier
blocked like a calibrated one. `core/outbound_scan.require_allowed` is the barrier
every outbound write passes (the planner's order, the council's packets, every
page): it now asks its own record first, and a gate that is not calibrated lets
the write through, naming the reason.

Delete `blocking()`'s call from `require_allowed` and the second test turns red
(the uncalibrated gate refuses the write that it may not refuse).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
_CORE = _REPO / "core"
for _path in (str(_CORE), str(_CORE / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import outbound_scan  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
SECRET = "api_key = aaaaaaaaaaaaaaaaaaaaaa"


class Calibrated(unittest.TestCase):
    def test_the_shipped_record_calibrates_the_scan_gate_and_the_secret_is_refused(self):
        may, why = outbound_scan.blocking()
        self.assertTrue(may, why)
        with self.assertRaises(outbound_scan.OutboundRefused):
            outbound_scan.require_allowed("write", "a note", body=SECRET,
                                          policy=POLICY)

    def test_an_uncalibrated_gate_may_not_block_and_says_so(self):
        folder = Path(tempfile.mkdtemp(prefix="ctl6-"))
        records = folder / "calibration.json"
        records.write_text(json.dumps([{
            "gate": "outbound-scan", "blocking": True, "samples": [],
            "gate_file": "core/scan_engine.py", "gate_digest": "0" * 64}]),
            encoding="utf-8")
        may, why = outbound_scan.blocking(records)
        self.assertFalse(may, why)
        verdict = outbound_scan.require_allowed(
            "write", "a note", body=SECRET, policy=POLICY, records=records)
        self.assertTrue(verdict.allowed, verdict)
        self.assertIn("may not block", verdict.reason)

    def test_a_record_bound_to_another_gate_digest_may_not_block(self):
        folder = Path(tempfile.mkdtemp(prefix="ctl6-"))
        shipped = json.loads(outbound_scan.calibration_path().read_text(
            encoding="utf-8"))
        mine = [one for one in shipped if one.get("gate") == "outbound-scan"]
        mine[0]["gate_digest"] = "f" * 64
        records = folder / "calibration.json"
        records.write_text(json.dumps(mine), encoding="utf-8")
        may, why = outbound_scan.blocking(records)
        self.assertFalse(may, why)
        self.assertIn("gate_changed_since_calibration", why)

    def test_the_tick_path_reaches_it(self):
        """The planner's order is scanned by the same barrier (a shipped caller)."""
        source = (_REPO / "packages" / "arguspilot" / "gov" / "lane_order.py"
                  ).read_text(encoding="utf-8")
        self.assertIn("outbound_scan.require_allowed", source)


if __name__ == "__main__":
    unittest.main()
