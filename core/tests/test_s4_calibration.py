#!/usr/bin/env python3
"""r49 (CTL-6#1/#2): a calibration record is measured, not typed.

`core/gate_calibration.py --record` read the `local` column of a record and
believed it; two hand-typed samples for `outbound-scan` calibrated the gate. The
checker now runs the gate over the corpus the record names (and checks the
corpus's digest), compares every sample's `local` with the gate's own answer, and
requires the platform's verdict and its stated source to be the corpus's.

Red first at `7836b042`: each node below was `calibrated: true` there.

Run: python -m unittest discover -s core/tests -p "test_s4_calibration.py" -v
"""
import hashlib
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "gate_calibration.py"
RECORD = ROOT / "docs" / "controls" / "calibration.json"


def load():
    spec = importlib.util.spec_from_file_location("_gate_calibration_r49", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def shipped():
    """The shipped `outbound-scan` record, deep-copied."""
    for record in json.loads(RECORD.read_text(encoding="utf-8")):
        if record["gate"] == "outbound-scan":
            return json.loads(json.dumps(record))
    raise AssertionError("the shipped record states no outbound-scan gate")


class Measured(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl6-r49-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def verdict(self, record, base_dir=ROOT, corpus_path=None):
        return self.mod.evaluate(record, base_dir=str(base_dir),
                                 corpus_path=corpus_path)

    def test_a_typed_record_is_not_calibrated(self):
        """The reader's record: two typed samples, no corpus, a real gate."""
        typed = {"gate": "outbound-scan", "blocking": True,
                 "gate_file": "core/scan_engine.py",
                 "gate_digest": shipped()["gate_digest"],
                 "samples": [
                     {"artifact_id": "fabricated-1", "platform": "rejected",
                      "local": "rejected", "source": "typed-by-hand"},
                     {"artifact_id": "fabricated-2", "platform": "accepted",
                      "local": "accepted", "source": "typed-by-hand"}]}
        verdict = self.verdict(typed)
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_corpus_unbound")

    def test_a_sample_the_corpus_does_not_state_is_refused(self):
        record = shipped()
        record["samples"].append({"artifact_id": "fabricated-1",
                                  "platform": "rejected", "local": "rejected",
                                  "source": "typed-by-hand"})
        verdict = self.verdict(record)
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_unmeasured_sample")

    def test_a_corpus_that_misstates_the_gate_is_refused(self):
        """A corpus of its own cannot fix a local verdict the gate does not give."""
        record = shipped()
        corpus_path = ROOT / record["corpus"]
        corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
        shutil.copytree(corpus_path.parent / "cases", self.tmp / "cases")
        accepted = [one for one in record["samples"]
                    if one["platform"] == "accepted"]
        case = [one for one in corpus["cases"]
                if one["id"] == accepted[0]["artifact_id"]][0]
        case["local_expected"] = "rejected"
        path = self.tmp / "cases.json"
        path.write_text(json.dumps(corpus), encoding="utf-8", newline="\n")
        record["corpus"] = str(path)
        record["corpus_sha256"] = self.mod.corpus_digest(
            path.read_bytes(), corpus["cases"], self.tmp)
        verdict = self.verdict(record, corpus_path=str(path))
        self.assertEqual(verdict["code"], "calibration_input_drift", verdict)

    def test_a_platform_verdict_outside_the_corpus_is_refused(self):
        record = shipped()
        accepted = [one for one in record["samples"]
                    if one["platform"] == "accepted"]
        accepted[0]["source"] = "typed-by-hand"
        verdict = self.verdict(record)
        self.assertEqual(verdict["code"], "calibration_platform_source")

    def test_a_changed_corpus_is_refused(self):
        record = shipped()
        record["corpus_sha256"] = "0" * 64
        verdict = self.verdict(record)
        self.assertEqual(verdict["code"], "calibration_corpus_changed")


if __name__ == "__main__":
    unittest.main()
