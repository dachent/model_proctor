#!/usr/bin/env python3
"""core/gate_calibration.py: a blocking gate proves both verdicts, and stays bound.

CTL-6 (5 #49; the R9 OM1-11 row). Round 2 adds: both sample classes are required,
a sample names its source, one artifact has one verdict, the record names the
gate's digest and a changed gate is no longer calibrated, and an empty
calibration file is refused.
"""
import hashlib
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
GATE_FILE = "core/scan_engine.py"
GATE_TEXT = (ROOT / "core" / "scan_engine.py").read_text(encoding="utf-8")
GATE_DIGEST = hashlib.sha256(
    (ROOT / "core" / "scan_engine.py").read_bytes().replace(b"\r\n", b"\n")
).hexdigest()
#: The fixture's corpus, built once (r49: a record is measured over one).
CORPUS = None
CORPUS_DIGEST = None
CLEAN_BODY = "a clean status note, no credential in it\n"
SECRET_BODY = 'api_key = "sk-' + "a" * 30 + '"\n'


def load():
    spec = importlib.util.spec_from_file_location("_gate_calibration_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sample(artifact, platform, local, source="platform run 1"):
    return {"artifact_id": artifact, "platform": platform, "local": local,
            "source": source}


def record(**over):
    base = {"gate": "outbound-scan", "blocking": True,
            "gate_file": GATE_FILE, "gate_digest": GATE_DIGEST,
            "corpus": str(CORPUS), "corpus_sha256": CORPUS_DIGEST,
            "samples": [sample("a-good", "accepted", "accepted"),
                        sample("a-bad", "rejected", "rejected")]}
    base.update(over)
    return base


def setUpModule():
    """One corpus for the fixture: the gate is run over it, as the checker does."""
    global CORPUS, CORPUS_DIGEST
    folder = Path(tempfile.mkdtemp(prefix="ctl6-corpus-"))
    (folder / "cases").mkdir()
    (folder / "cases" / "clean.txt").write_text(CLEAN_BODY, encoding="utf-8",
                                                newline="")
    (folder / "cases" / "secret.txt").write_text(SECRET_BODY, encoding="utf-8",
                                                 newline="")
    policy = {"scan": "secret-engine/v1", "fail_closed": True}
    mod = load()
    clean = mod.measured_verdict("outbound-scan", CLEAN_BODY, {"policy": policy})
    secret = mod.measured_verdict("outbound-scan", SECRET_BODY, {"policy": policy})
    assert (clean, secret) == ("accepted", "rejected"), (clean, secret)
    body = {"schema": "bvh.calibration.cases/1",
            "gates": {"outbound-scan": {"blocking": True, "file": GATE_FILE,
                                        "policy": policy}},
            "cases": [
                {"id": "a-good", "gate": "outbound-scan",
                 "file": "cases/clean.txt", "platform": "accepted",
                 "local_expected": clean, "source": "platform run 1"},
                {"id": "a-bad", "gate": "outbound-scan",
                 "file": "cases/secret.txt", "platform": "rejected",
                 "local_expected": secret, "source": "platform run 1"}]}
    CORPUS = folder / "cases.json"
    CORPUS.write_text(json.dumps(body), encoding="utf-8", newline="\n")
    CORPUS_DIGEST = mod.corpus_digest(CORPUS.read_bytes(), body["cases"], folder)


def tearDownModule():
    if CORPUS is not None:
        shutil.rmtree(CORPUS.parent, ignore_errors=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl6-"))
        (self.tmp / "gate.txt").write_text(GATE_TEXT, encoding="utf-8", newline="")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def evaluate(self, **over):
        return self.mod.evaluate(record(**over), base_dir=str(ROOT),
                                 corpus_path=str(CORPUS))


class Blocking(Base):
    def test_a_gate_with_no_record_is_refused(self):
        verdict = self.evaluate(samples=[])
        self.assertFalse(verdict["calibrated"])
        self.assertEqual(verdict["code"], "gate_uncalibrated")

    def test_require_blocking_raises_for_an_uncalibrated_gate(self):
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.mod.require_blocking(record(samples=[]), base_dir=str(ROOT))
        self.assertEqual(ctx.exception.code, "gate_uncalibrated")

    def test_require_blocking_passes_a_calibrated_gate(self):
        self.assertTrue(self.mod.require_blocking(record(), base_dir=str(ROOT),
                                                  corpus_path=str(CORPUS)))

    def test_a_record_that_claims_calibration_without_samples_is_refused(self):
        verdict = self.evaluate(samples=[], calibrated=True)
        self.assertEqual(verdict["code"], "calibration_claim_without_evidence")

    def test_an_advisory_gate_must_say_why(self):
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.evaluate(blocking=False, samples=[], gate_file=None,
                          gate_digest=None)
        self.assertEqual(ctx.exception.code, "advisory_reason_missing")

    def test_an_advisory_gate_with_a_reason_blocks_nothing(self):
        verdict = self.evaluate(blocking=False, samples=[], reason="informational",
                                gate_file=None, gate_digest=None)
        self.assertEqual(verdict["code"], "gate_advisory")
        self.assertFalse(verdict["blocking"])


class Samples(Base):
    def test_a_local_check_that_passes_a_platform_rejected_sample_is_not_calibrated(self):
        verdict = self.evaluate(samples=[
            sample("a-good", "accepted", "accepted"),
            sample("a-bad", "rejected", "accepted")])
        self.assertEqual(verdict["code"], "calibration_missed_rejection")

    def test_a_check_that_rejects_an_accepted_sample_is_not_calibrated(self):
        verdict = self.evaluate(samples=[
            sample("a-good", "accepted", "rejected"),
            sample("a-bad", "rejected", "rejected")])
        self.assertEqual(verdict["code"], "calibration_false_positive")

    def test_a_record_without_a_platform_rejection_is_not_calibrated(self):
        verdict = self.evaluate(samples=[sample("a-good", "accepted", "accepted")])
        self.assertEqual(verdict["code"], "calibration_no_rejected_sample")

    def test_a_matching_record_is_calibrated(self):
        verdict = self.evaluate()
        self.assertTrue(verdict["calibrated"])
        self.assertEqual(verdict["counts"]["agreed_accepted"], 1)
        self.assertEqual(verdict["counts"]["agreed_rejected"], 1)

    def test_one_artifact_with_two_verdicts_is_refused(self):
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.evaluate(samples=[sample("a", "rejected", "rejected"),
                                   sample("a", "accepted", "accepted")])
        self.assertEqual(ctx.exception.code, "calibration_sample_contradiction")

    def test_a_sample_without_its_source_is_refused(self):
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.evaluate(samples=[sample("a", "accepted", "accepted",
                                          source="")])
        self.assertEqual(ctx.exception.code, "calibration_sample_shape")

    def test_an_unknown_verdict_word_is_refused(self):
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.evaluate(samples=[sample("a", "maybe", "accepted")])
        self.assertEqual(ctx.exception.code, "calibration_bad_verdict")

    def test_blocking_must_be_a_boolean(self):
        with self.assertRaises(self.mod.GateRefused):
            self.evaluate(blocking="yes")


class Binding(Base):
    def test_a_changed_gate_is_no_longer_calibrated(self):
        verdict = self.evaluate(gate_digest="0" * 64)
        self.assertEqual(verdict["code"], "gate_changed_since_calibration")

    def test_a_record_that_names_no_gate_is_not_calibrated(self):
        verdict = self.evaluate(gate_file=None, gate_digest=None)
        self.assertEqual(verdict["code"], "calibration_gate_unbound")

    def test_an_empty_calibration_file_is_refused(self):
        path = self.tmp / "calibration.json"
        path.write_text("[]", encoding="utf-8")
        with self.assertRaises(self.mod.GateRefused) as ctx:
            self.mod.load(path)
        self.assertEqual(ctx.exception.code, "records_none")


class Cli(Base):
    def write(self, records):
        path = self.tmp / "calibration.json"
        path.write_text(json.dumps(records), encoding="utf-8", newline="")
        return path

    def go(self, records):
        path = self.write(records)
        return subprocess.run([sys.executable, str(MODULE), "--record", str(path),
                               "--base-dir", str(ROOT)],
                              capture_output=True, text=True, timeout=120)

    def test_the_cli_exits_one_on_a_missed_rejection(self):
        run = self.go([record(samples=[sample("a-good", "accepted", "accepted"),
                                       sample("a-bad", "rejected", "accepted")])])
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"],
                         "calibration_missed_rejection")

    def test_the_cli_passes_a_calibrated_gate(self):
        run = subprocess.run([sys.executable, str(MODULE), "--record",
                              str(ROOT / "docs" / "controls" / "calibration.json"),
                              "--base-dir", str(ROOT)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_the_cli_refuses_an_empty_file_with_counts(self):
        path = self.tmp / "calibration.json"
        path.write_text("", encoding="utf-8")
        run = subprocess.run([sys.executable, str(MODULE), "--record", str(path)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "inputs_incomplete")


if __name__ == "__main__":
    unittest.main()
