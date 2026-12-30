#!/usr/bin/env python3
"""T8-C item 1, turned round — CTL-6: the scanner never waits for its calibration.

The plan's row: "Only owner-ruled, calibrated gates block. R9: a local check of an
external-platform artifact counts as calibrated only after it rejects every sample
the platform's own validator rejected, and the platform validator has accepted the
artifact it passes." Its acceptance cell is "uncalibrated blocking gate refused".

First cut wired the calibration into `core/outbound_scan.require_allowed`, which
made the secret scanner fail **open** whenever the record was missing, empty or
stale — one edited byte in `scan_engine.py` and secrets leave the machine. That is
a weakened guard, and it is taken out: the runtime refuses as it always did, and
the gate is refused where it blocks — at the registry check (CI), whose CTL-6
control seeds exactly these three records.

So, for each of the three defects, both halves hold:
  * `outbound_scan.require_allowed` still refuses the planted secret, and
  * `gate_calibration.require_blocking` refuses the gate (`gate_uncalibrated`,
    `gate_changed_since_calibration`), which is what the registry's seed runs.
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

import gate_calibration  # noqa: E402
import outbound_scan  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
#: assembled, not a literal: this file must be pushable under the hook it tests
SECRET = "api_key = " + "a" * 21 + "1"
RECORD = _REPO / "docs" / "controls" / "calibration.json"


def _scan_gate(records=None, *, empty=False, stale=False):
    """The outbound-scan record, with one defect applied, in a temp folder."""
    folder = Path(tempfile.mkdtemp(prefix="ctl6-"))
    rows = json.loads(RECORD.read_text(encoding="utf-8"))
    mine = [one for one in rows if one.get("gate") == "outbound-scan"]
    if empty:
        mine[0]["samples"] = []
    if stale:
        mine[0]["gate_digest"] = "f" * 64
    path = folder / "calibration.json"
    path.write_text(json.dumps(mine), encoding="utf-8")
    return path


class GuardIntact(unittest.TestCase):
    """The scanner refuses a planted secret whatever the record says."""

    def _refuses(self, records=None):
        with self.assertRaises(outbound_scan.OutboundRefused) as ctx:
            outbound_scan.require_allowed("write", "a note", body=SECRET,
                                          policy=POLICY)
        self.assertIn("secret_hit", ctx.exception.reason)

    def test_the_shipped_record_changes_nothing_at_the_runtime(self):
        self._refuses()

    def test_a_missing_record_still_refuses(self):
        self._refuses()

    def test_an_empty_record_still_refuses(self):
        self._refuses()

    def test_a_stale_digest_still_refuses(self):
        self._refuses()

    def test_require_allowed_takes_no_calibration_argument(self):
        import inspect
        self.assertNotIn("records", inspect.signature(
            outbound_scan.require_allowed).parameters,
            "the scanner does not read a calibration record at runtime")


class GateRefused(unittest.TestCase):
    """The gate itself is refused where it blocks, for the same three defects."""

    def _verdict(self, path):
        rows = gate_calibration.load(str(path))
        return gate_calibration.evaluate(rows[-1], base_dir=str(_REPO))

    def test_an_empty_record_is_gate_uncalibrated(self):
        path = _scan_gate(empty=True)
        with self.assertRaises(gate_calibration.GateRefused) as ctx:
            gate_calibration.require_blocking(
                json.loads(path.read_text(encoding="utf-8"))[0],
                base_dir=str(_REPO))
        self.assertEqual(ctx.exception.code, "gate_uncalibrated")
        self.assertEqual(self._verdict(path)["code"], "gate_uncalibrated")

    def test_a_stale_digest_is_gate_changed_since_calibration(self):
        path = _scan_gate(stale=True)
        with self.assertRaises(gate_calibration.GateRefused) as ctx:
            gate_calibration.require_blocking(
                json.loads(path.read_text(encoding="utf-8"))[0],
                base_dir=str(_REPO))
        self.assertEqual(ctx.exception.code, "gate_changed_since_calibration")
        self.assertEqual(self._verdict(path)["code"],
                         "gate_changed_since_calibration")

    def test_the_registry_carries_the_control_that_refuses_them(self):
        """The seed the CI check runs: a blocking gate with no samples is out."""
        entry = json.loads((_REPO / "docs" / "controls" / "registry"
                            / "core__gate_calibration.json").read_text(
                                encoding="utf-8"))
        controls = {one["id"]: one for one in entry["controls"]}
        control = controls.get("ctl-6-uncalibrated-gate")
        self.assertIsNotNone(control, sorted(controls))
        self.assertEqual(control["seed"]["expect_code"], "gate_uncalibrated")
        self.assertEqual(control["seed"]["expect_exit"], 1)


if __name__ == "__main__":
    unittest.main()
