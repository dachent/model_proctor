#!/usr/bin/env python3
"""CTL-6#1 at the shipped CI door: `core/control_registry.py --check` refuses an
uncalibrated blocking gate, as a child process, on a planted tree.

The door is `_calibration_problems` -> `gate_calibration.evaluate_all` ->
`evaluate`; the clause's own code for a blocking gate with no samples is
`gate_uncalibrated` (`core/gate_calibration.py:146`). The tree is the one the
registry's own tests plant: one module with a literal `CONTROLS`, one stub test,
`docs/controls/{registry,exempt,retired.json}` — and, for this clause, a
`docs/controls/calibration.json`. The calibrated twin also carries what L-2
measures it over: the shipped `docs/controls/calibration-corpus` and a
byte-equal `core/scan_engine.py` (the module the checker runs).

Red first, by either cut of the door:

  * `_calibration_problems` -> `return []`: the check exits 0 (the uncalibrated
    gate is never read);
  * `if not samples:` -> `if False:` in `gate_calibration.py:146`: the check
    still exits 1, but the code word is no longer `gate_uncalibrated`.

Run: python -m unittest discover -s core/tests -p "test_o3_registry_calibration_door.py" -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "control_registry.py"
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

MODULE_TEXT = ('CONTROLS = ("ctl-x-one",)\n\n\ndef main():\n    return 0\n\n\n'
               'if __name__ == "__main__":\n    raise SystemExit(main())\n')
STUB_TEST = ('import unittest\n\n\nclass Stub(unittest.TestCase):\n'
             '    def test_ok(self):\n        pass\n')


def entry():
    return {
        "id": "ctl-x-one", "requirement": "CTL-1", "owner_step": "S4",
        "module": "tool.py", "state": "live",
        "entry_point": ["python", "{repo}/tool.py"],
        "seed": {"files": {"data.json": "BAD"}, "args": ["{tree}/data.json"],
                 "expect_exit": 1, "expect_code": "refused"},
        "twin": {"files": {"data.json": "GOOD"}, "args": ["{tree}/data.json"],
                 "expect_exit": 0},
        "acceptance_test": "core/tests/test_stub.py::Stub::test_ok",
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl6-door-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        (self.tmp / "core" / "tests").mkdir(parents=True)
        (self.tmp / "tool.py").write_text(MODULE_TEXT, encoding="utf-8",
                                          newline="")
        (self.tmp / "core" / "tests" / "test_stub.py").write_text(
            STUB_TEST, encoding="utf-8", newline="")
        controls = self.tmp / "docs" / "controls"
        (controls / "registry").mkdir(parents=True)
        (controls / "exempt").mkdir(parents=True)
        (controls / "registry" / "tool.json").write_text(
            json.dumps({"schema": "bvh.controls.registry/1", "module": "tool.py",
                        "controls": [entry()]}, indent=2),
            encoding="utf-8", newline="")
        (controls / "retired.json").write_text(
            json.dumps({"schema": "bvh.controls.retired/1", "controls": []}),
            encoding="utf-8", newline="")
        self.controls = controls

    def calibration(self, records):
        (self.controls / "calibration.json").write_text(
            json.dumps(records, indent=2), encoding="utf-8", newline="")

    def uncalibrated(self):
        self.calibration([{"gate": "the-conformance-gate", "blocking": True,
                           "samples": []}])

    def calibrated(self):
        # S4-O27 (L-2): the record's local column is measured, so the planted
        # tree carries the shipped corpus and a byte-equal `scan_engine.py`, and
        # the record is the shipped blocking one over them
        import gate_calibration
        shutil.copytree(
            str(ROOT / "docs" / "controls" / "calibration-corpus"),
            str(self.controls / "calibration-corpus"))
        shutil.copyfile(str(ROOT / "core" / "scan_engine.py"),
                        str(self.tmp / "core" / "scan_engine.py"))
        records = gate_calibration.load(
            str(ROOT / "docs" / "controls" / "calibration.json"),
            base_dir=str(ROOT))
        self.calibration([one for one in records if one["blocking"]])

    def check(self):
        """The shipped command, as a child process, on the planted tree."""
        done = subprocess.run(
            [sys.executable, str(MODULE), "--check", "--root", str(self.tmp),
             "--local"], capture_output=True, text=True, encoding="utf-8",
            timeout=300)
        try:
            report = json.loads(done.stdout)
        except ValueError:
            report = {"ok": None, "code": "unreadable",
                      "stdout": done.stdout[-400:], "stderr": done.stderr[-400:]}
        return done.returncode, report


class Door(Base):
    def test_an_uncalibrated_blocking_gate_reds_the_registry_check(self):
        self.uncalibrated()
        rc, report = self.check()
        self.assertEqual(rc, 1, report)
        self.assertFalse(report.get("ok"), report)
        self.assertEqual(report.get("code"), "gate_uncalibrated", report)
        self.assertIn("blocking gate", json.dumps(report), report)

    def test_the_calibrated_twin_is_green(self):
        self.calibrated()
        rc, report = self.check()
        self.assertEqual(rc, 0, report)
        self.assertTrue(report.get("ok"), report)
        self.assertIsNone(report.get("code"), report)


if __name__ == "__main__":
    unittest.main()
