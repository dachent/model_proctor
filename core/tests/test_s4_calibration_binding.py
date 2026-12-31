#!/usr/bin/env python3
"""L-2: the calibration corpus is the shipped one, digested over its case files.

`evaluate` believed the record's `corpus` path (a forged corpus calibrated), its
`corpus_sha256` hashed `cases.json` only (every body could be rewritten under the
same digest), a case file could be `../outside.txt`, `gate_file` was never bound
to the module the measurement actually imported, and a duplicate sample was
folded into a dict. The record's corpus is now the fixed
`docs/controls/calibration-corpus/cases.json` under the base, its digest covers
each case body, a case path stays inside the corpus folder, ids are unique, and
the named gate file's bytes must be the measured module's.

Run: python -m unittest discover -s core/tests -p "test_s4_calibration_binding.py" -v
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
CLEAN = "a clean status note, no credential in it\n"
SECRET = 'api_key = "sk-' + "a" * 30 + '"\n'


def load():
    spec = importlib.util.spec_from_file_location("_gate_calibration_l2", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def folded(data):
    return data.replace(b"\r\n", b"\n")


def digest(raw, cases, folder):
    """The corpus's digest: its text and every case file's bytes (L-2)."""
    value = hashlib.sha256(folded(raw))
    for case in cases:
        body = (Path(folder) / case["file"]).read_bytes()
        value.update(b"\0id\0" + case["id"].encode("utf-8"))
        value.update(b"\0file\0" + case["file"].encode("utf-8"))
        value.update(b"\0body\0" + hashlib.sha256(folded(body)).digest())
    return value.hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.holder = tempfile.TemporaryDirectory(prefix="ctl6-l2-")
        self.addCleanup(self.holder.cleanup)
        self.base = Path(self.holder.name)
        (self.base / "core").mkdir(parents=True)
        shutil.copyfile(ROOT / "core" / "scan_engine.py",
                        self.base / "core" / "scan_engine.py")
        self.folder = self.base / "docs" / "controls" / "calibration-corpus"
        (self.folder / "cases").mkdir(parents=True)
        (self.folder / "cases" / "clean.txt").write_text(
            CLEAN, encoding="utf-8", newline="")
        (self.folder / "cases" / "secret.txt").write_text(
            SECRET, encoding="utf-8", newline="")
        self.corpus = {
            "schema": "bvh.calibration.cases/1",
            "gates": {"outbound-scan": {"blocking": True,
                                        "file": "core/scan_engine.py",
                                        "policy": dict(POLICY)}},
            "cases": [
                {"id": "a-good", "gate": "outbound-scan",
                 "file": "cases/clean.txt", "platform": "accepted",
                 "local_expected": "accepted", "source": "recorded: accepted"},
                {"id": "a-bad", "gate": "outbound-scan",
                 "file": "cases/secret.txt", "platform": "rejected",
                 "local_expected": "rejected", "source": "recorded: rejected"},
            ],
        }
        self.write_corpus(self.corpus)

    def write_corpus(self, document, where=None):
        where = where or (self.folder / "cases.json")
        Path(where).write_text(json.dumps(document, indent=2),
                               encoding="utf-8", newline="\n")
        return Path(where)

    def digest_of(self, where=None, document=None, folder=None):
        where = Path(where or (self.folder / "cases.json"))
        document = document or json.loads(where.read_text(encoding="utf-8"))
        return digest(where.read_bytes(), document["cases"],
                      folder or self.folder)

    def gate_digest(self, relative="core/scan_engine.py"):
        return hashlib.sha256(folded(
            (self.base / relative).read_bytes())).hexdigest()

    def record(self, **over):
        base = {
            "gate": "outbound-scan", "blocking": True,
            "gate_file": "core/scan_engine.py",
            "gate_digest": self.gate_digest(),
            "corpus": CORPUS_REL,
            "corpus_sha256": self.digest_of(),
            "samples": [
                {"artifact_id": "a-good", "platform": "accepted",
                 "local": "accepted", "source": "recorded: accepted"},
                {"artifact_id": "a-bad", "platform": "rejected",
                 "local": "rejected", "source": "recorded: rejected"},
            ],
        }
        base.update(over)
        return base

    def verdict(self, record):
        return self.mod.evaluate(record, base_dir=str(self.base))


class CorpusBinding(Base):
    def test_a_corpus_of_its_own_is_not_the_shipped_one(self):
        """A record that names another corpus is refused, not measured."""
        forged = self.base / "forged" / "cases.json"
        forged.parent.mkdir()
        self.write_corpus(self.corpus, forged)
        record = self.record(
            corpus="forged/cases.json",
            corpus_sha256=self.digest_of(forged))
        verdict = self.verdict(record)
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_corpus_unbound", verdict)

    def test_a_case_body_changed_after_the_record_voids_it(self):
        """The digest covers the case files, not only `cases.json`."""
        record = self.record()
        (self.folder / "cases" / "clean.txt").write_text(
            "another clean note, still no credential\n", encoding="utf-8",
            newline="")
        verdict = self.verdict(record)
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_corpus_changed", verdict)

    def test_a_case_file_that_leaves_the_folder_is_refused(self):
        body = self.folder.parent / "outside-clean.txt"
        body.write_text(CLEAN, encoding="utf-8", newline="")
        document = json.loads(json.dumps(self.corpus))
        document["cases"][0]["file"] = "../outside-clean.txt"
        self.write_corpus(document)
        record = self.record()
        verdict = self.verdict(record)
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_corpus_unreadable",
                         verdict)
        self.assertIn("leaves", (verdict.get("detail") or "").lower(), verdict)

    def test_two_cases_with_one_id_are_refused(self):
        document = json.loads(json.dumps(self.corpus))
        document["cases"].append(dict(document["cases"][0]))
        self.write_corpus(document)
        record = self.record()
        verdict = self.verdict(record)
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_corpus_unreadable",
                         verdict)


class SampleIds(Base):
    def test_one_artifact_appears_in_the_record_once(self):
        record = self.record()
        record["samples"].append(dict(record["samples"][0]))
        with self.assertRaises(self.mod.GateRefused) as caught:
            self.verdict(record)
        self.assertEqual(caught.exception.code,
                         "calibration_sample_contradiction")
        self.assertIn("twice", caught.exception.detail)


class GateModule(Base):
    def test_the_named_gate_file_is_the_module_that_is_measured(self):
        """A README bound as the gate is refused: the check measures scan_engine."""
        readme = self.base / "README.md"
        readme.write_text("the measured gate is not this file\n",
                          encoding="utf-8", newline="\n")
        document = json.loads(json.dumps(self.corpus))
        document["gates"]["outbound-scan"]["file"] = "README.md"
        self.write_corpus(document)
        record = self.record(gate_file="README.md",
                             gate_digest=self.gate_digest("README.md"))
        verdict = self.verdict(record)
        self.assertFalse(verdict["calibrated"], verdict)
        self.assertEqual(verdict["code"], "calibration_gate_unmeasured", verdict)


if __name__ == "__main__":
    unittest.main()
