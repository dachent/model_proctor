#!/usr/bin/env python3
"""L-1: calibrated means the gate's measured verdict equals the platform's.

`evaluate` checked that the gate answers what the corpus's `local_expected`
says, and that the record agrees with the corpus's platform column, but never
that the gate's own answer equals the **platform's** verdict. A corpus could
therefore record a known miss — platform `rejected`, `local_expected`
`accepted` — and a record claiming `local: rejected` calibrated the gate: the
gate accepted an artifact the platform rejected and the checker said
`calibrated: true`.

The node builds a corpus tree (the fixed relative path under a temp base, a
byte copy of the shipped gate) with one clean artifact and one known miss, and
runs the shipped `evaluate`. Red at the base: `calibrated: true`, `missed: 0`.

Run: python -m unittest discover -s core/tests -p "test_s4_calibration_measured.py" -v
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
CORPUS_REL = "docs/controls/calibration-corpus/cases.json"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


def load():
    spec = importlib.util.spec_from_file_location("_gate_calibration_l1", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def folded(data):
    return data.replace(b"\r\n", b"\n")


def corpus_tree(base):
    """A base tree with the shipped gate and a corpus holding a known miss."""
    base = Path(base)
    (base / "core").mkdir(parents=True)
    shutil.copyfile(ROOT / "core" / "scan_engine.py",
                    base / "core" / "scan_engine.py")
    folder = base / "docs" / "controls" / "calibration-corpus"
    (folder / "cases").mkdir(parents=True)
    bodies = {
        "clean-note": "a clean status note, no credential in it\n",
        "known-miss": "another clean note, still no credential\n",
    }
    for name, body in bodies.items():
        (folder / "cases" / (name + ".txt")).write_text(
            body, encoding="utf-8", newline="")
    document = {
        "schema": "bvh.calibration.cases/1",
        "note": "a known miss: the platform rejected what the local check passes",
        "gates": {"outbound-scan": {"blocking": True,
                                    "file": "core/scan_engine.py",
                                    "policy": dict(POLICY)}},
        "cases": [
            {"id": "clean-note", "gate": "outbound-scan",
             "file": "cases/clean-note.txt", "platform": "accepted",
             "local_expected": "accepted", "source": "recorded: accepted"},
            {"id": "known-miss", "gate": "outbound-scan",
             "file": "cases/known-miss.txt", "platform": "rejected",
             "local_expected": "accepted", "source": "recorded: rejected"},
        ],
    }
    path = folder / "cases.json"
    path.write_text(json.dumps(document, indent=2), encoding="utf-8",
                    newline="\n")
    return path, document


class KnownMiss(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.holder = tempfile.TemporaryDirectory(prefix="ctl6-l1-")
        self.addCleanup(self.holder.cleanup)
        self.base = Path(self.holder.name)
        self.corpus, document = corpus_tree(self.base)

    def record(self):
        gate_digest = hashlib.sha256(folded(
            (self.base / "core" / "scan_engine.py").read_bytes())).hexdigest()
        document = json.loads(self.corpus.read_text(encoding="utf-8"))
        return {
            "gate": "outbound-scan", "blocking": True,
            "gate_file": "core/scan_engine.py", "gate_digest": gate_digest,
            "corpus": CORPUS_REL,
            "corpus_sha256": self.mod.corpus_digest(
                self.corpus.read_bytes(), document["cases"], self.corpus.parent),
            "samples": [
                {"artifact_id": "clean-note", "platform": "accepted",
                 "local": "accepted", "source": "recorded: accepted"},
                # the record claims the local check rejected the known miss; the
                # gate's own answer (measured below) is accepted
                {"artifact_id": "known-miss", "platform": "rejected",
                 "local": "rejected", "source": "recorded: rejected"},
            ],
        }

    def test_a_known_miss_is_not_calibrated_and_counts_as_missed(self):
        verdict = self.mod.evaluate(self.record(), base_dir=str(self.base))
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_missed_rejection", verdict)
        self.assertEqual(verdict["counts"]["missed"], 1, verdict)

    def test_the_gate_answers_what_the_corpus_calls_its_local_verdict(self):
        """The fixture's premise: the shipped gate accepts both clean bodies."""
        for body in ("a clean status note, no credential in it\n",
                     "another clean note, still no credential\n"):
            self.assertEqual(
                self.mod.measured_verdict("outbound-scan", body,
                                          {"policy": dict(POLICY)}),
                "accepted")


if __name__ == "__main__":
    unittest.main()
