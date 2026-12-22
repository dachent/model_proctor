#!/usr/bin/env python3
"""core/gate_calibration.py: an uncalibrated blocking gate is refused (CTL-6).

5 #49 and the R9 OM1-11 row: "a local validator that passes a platform-rejected
fixture is not counted calibrated". The samples here are the platform's own
verdicts beside the local check's, so a matching record and a missed rejection
differ in nothing but one word.
"""
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "gate_calibration.py"


def load():
    spec = importlib.util.spec_from_file_location("_gate_calibration_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def record(**over):
    base = {"gate": "manifest-shape", "blocking": True, "samples": [
        {"artifact_id": "a-good", "platform": "accepted", "local": "accepted"},
        {"artifact_id": "a-bad", "platform": "rejected", "local": "rejected"}]}
    base.update(over)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def evaluate(self, **over):
        return self.mod.evaluate(record(**over))


class Blocking(Base):
    def test_a_gate_with_no_record_is_refused(self):
        verdict = self.evaluate(samples=[])
        self.assertFalse(verdict["calibrated"])
        self.assertEqual(verdict["code"], "gate_uncalibrated")
        self.assertTrue(verdict["blocking"])

    def test_require_blocking_raises_for_an_uncalibrated_gate(self):
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.mod.require_blocking(record(samples=[]))
        self.assertEqual(ctx.exception.code, "gate_uncalibrated")

    def test_require_blocking_passes_a_calibrated_gate(self):
        self.assertTrue(self.mod.require_blocking(record()))

    def test_a_record_that_claims_calibration_without_samples_is_refused(self):
        verdict = self.evaluate(samples=[], calibrated=True)
        self.assertEqual(verdict["code"], "calibration_claim_without_evidence")


class Samples(Base):
    def test_a_local_check_that_passes_a_platform_rejected_sample_is_not_calibrated(self):
        verdict = self.evaluate(samples=[
            {"artifact_id": "a-good", "platform": "accepted", "local": "accepted"},
            {"artifact_id": "a-bad", "platform": "rejected", "local": "accepted"}])
        self.assertFalse(verdict["calibrated"])
        self.assertEqual(verdict["code"], "calibration_missed_rejection")
        self.assertEqual(verdict["counts"]["missed"], 1)

    def test_a_check_that_rejects_everything_is_not_calibrated(self):
        verdict = self.evaluate(samples=[
            {"artifact_id": "a-good", "platform": "accepted", "local": "rejected"},
            {"artifact_id": "a-bad", "platform": "rejected", "local": "rejected"}])
        self.assertFalse(verdict["calibrated"])
        self.assertEqual(verdict["code"], "calibration_no_agreement")

    def test_a_matching_record_is_calibrated(self):
        verdict = self.evaluate()
        self.assertTrue(verdict["calibrated"])
        self.assertIsNone(verdict["code"])
        self.assertEqual(verdict["counts"]["agreed_accepted"], 1)
        self.assertEqual(verdict["counts"]["agreed_rejected"], 1)

    def test_an_unknown_verdict_word_is_refused(self):
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.evaluate(samples=[{"artifact_id": "a", "platform": "maybe",
                                    "local": "accepted"}])
        self.assertEqual(ctx.exception.code, "calibration_bad_verdict")

    def test_a_sample_missing_a_field_is_refused(self):
        with self.assertRaises(self.mod.GateRefused):
            self.evaluate(samples=[{"artifact_id": "a", "platform": "accepted"}])

    def test_blocking_must_be_a_boolean(self):
        with self.assertRaises(self.mod.GateRefused):
            self.evaluate(blocking="yes")


class Advisory(Base):
    def test_an_advisory_gate_blocks_nothing(self):
        verdict = self.evaluate(blocking=False, samples=[])
        self.assertEqual(verdict["code"], "gate_advisory")
        self.assertFalse(verdict["blocking"])
        self.assertTrue(self.mod.evaluate_all([record(blocking=False)])["ok"])


class Cli(Base):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl6-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, records):
        path = self.tmp / "calibration.json"
        path.write_text(json.dumps(records), encoding="utf-8")
        return path

    def test_the_cli_exits_one_on_a_missed_rejection(self):
        path = self.write([record(samples=[
            {"artifact_id": "a-good", "platform": "accepted", "local": "accepted"},
            {"artifact_id": "a-bad", "platform": "rejected", "local": "accepted"}])])
        run = subprocess.run([sys.executable, str(MODULE), "--record", str(path)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"],
                         "calibration_missed_rejection")

    def test_the_cli_passes_a_calibrated_gate(self):
        path = self.write([record()])
        run = subprocess.run([sys.executable, str(MODULE), "--record", str(path)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_an_empty_record_file_is_refused_with_counts(self):
        path = self.tmp / "calibration.json"
        path.write_text("", encoding="utf-8")
        run = subprocess.run([sys.executable, str(MODULE), "--record", str(path)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1)
        document = json.loads(run.stdout)
        self.assertEqual(document["code"], "inputs_incomplete")
        self.assertEqual(document["counts"]["failed"], 1)


if __name__ == "__main__":
    unittest.main()
