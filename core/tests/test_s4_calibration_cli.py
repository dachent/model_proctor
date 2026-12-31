#!/usr/bin/env python3
"""L-6: the calibration CLI answers a document, and its documented call works.

Three faults the reader found: a corpus whose policy the gate refuses crashed
`measured_verdict` with a raw `PolicyRefused` traceback; the documented
`python core/gate_calibration.py --record docs/controls/calibration.json` (no
`--base-dir`) resolved the gate under `docs/controls/`, so the shipped record
failed with `gate_changed_since_calibration`; and `scripts/build_calibration.py`
crashed with `KeyError: 'detail'` on a failed calibration because
`evaluate_all()` returned no detail for a bad record.

The node runs the shipped commands. Red at the base: (1) exit 1 with an empty
stdout and a traceback; (2) exit 1 `gate_changed_since_calibration`; (3) the
builder's traceback.

Run: python -m unittest discover -s core/tests -p "test_s4_calibration_cli.py" -v
"""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "gate_calibration.py"
BUILDER = ROOT / "scripts" / "build_calibration.py"
RECORD = ROOT / "docs" / "controls" / "calibration.json"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
CLEAN = "a clean status note, no credential in it\n"
SECRET = 'api_key = "sk-' + "a" * 30 + '"\n'


def folded(data):
    return data.replace(b"\r\n", b"\n")


def digest(raw, cases, folder):
    value = hashlib.sha256(folded(raw))
    for case in cases:
        body = (Path(folder) / case["file"]).read_bytes()
        value.update(b"\0id\0" + case["id"].encode("utf-8"))
        value.update(b"\0file\0" + case["file"].encode("utf-8"))
        value.update(b"\0body\0" + hashlib.sha256(folded(body)).digest())
    return value.hexdigest()


def build_tree(base, policy=None, known_miss=False):
    """A base tree: the gate, the corpus at its fixed path, and the record."""
    base = Path(base)
    (base / "core").mkdir(parents=True)
    shutil.copyfile(ROOT / "core" / "scan_engine.py",
                    base / "core" / "scan_engine.py")
    folder = base / "docs" / "controls" / "calibration-corpus"
    (folder / "cases").mkdir(parents=True)
    (folder / "cases" / "clean.txt").write_text(CLEAN, encoding="utf-8",
                                                newline="")
    (folder / "cases" / "secret.txt").write_text(SECRET, encoding="utf-8",
                                                 newline="")
    document = {
        "schema": "bvh.calibration.cases/1",
        "gates": {"outbound-scan": {"blocking": True,
                                    "file": "core/scan_engine.py",
                                    "policy": dict(policy if policy is not None
                                                   else POLICY)}},
        "cases": [
            {"id": "a-good", "gate": "outbound-scan", "file": "cases/clean.txt",
             "platform": "rejected" if known_miss else "accepted",
             "local_expected": "accepted",
             "source": "recorded: accepted"},
            {"id": "a-bad", "gate": "outbound-scan", "file": "cases/secret.txt",
             "platform": "rejected", "local_expected": "rejected",
             "source": "recorded: rejected"},
        ],
    }
    corpus = folder / "cases.json"
    corpus.write_text(json.dumps(document, indent=2), encoding="utf-8",
                      newline="\n")
    record = {
        "gate": "outbound-scan", "blocking": True,
        "gate_file": "core/scan_engine.py",
        "gate_digest": hashlib.sha256(folded(
            (base / "core" / "scan_engine.py").read_bytes())).hexdigest(),
        "corpus": "docs/controls/calibration-corpus/cases.json",
        "corpus_sha256": digest(corpus.read_bytes(), document["cases"], folder),
        "samples": [
            {"artifact_id": "a-good",
             "platform": "rejected" if known_miss else "accepted",
             "local": "accepted", "source": "recorded: accepted"},
            {"artifact_id": "a-bad", "platform": "rejected",
             "local": "rejected", "source": "recorded: rejected"},
        ],
    }
    path = base / "calibration.json"
    path.write_text(json.dumps([record], indent=2), encoding="utf-8",
                    newline="\n")
    return path


def run(argv, cwd):
    return subprocess.run([sys.executable, *argv], cwd=str(cwd),
                          capture_output=True, text=True, timeout=300)


class TheDocumentedCall(unittest.TestCase):
    def test_the_shipped_record_passes_without_a_base_dir(self):
        done = run([str(MODULE), "--record", str(RECORD)], cwd=ROOT)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["ok"])

    def test_a_policy_the_gate_refuses_is_a_named_refusal(self):
        with tempfile.TemporaryDirectory(prefix="ctl6-policy-") as tmp:
            record = build_tree(tmp, policy={})
            done = run([str(MODULE), "--record", str(record),
                        "--base-dir", tmp], cwd=tmp)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], "calibration_gate_unmeasurable", report)

    def test_a_failed_calibration_build_is_a_json_refusal(self):
        with tempfile.TemporaryDirectory(prefix="ctl6-build-") as tmp:
            build_tree(tmp, known_miss=True)
            done = run([str(BUILDER), "--root", tmp], cwd=ROOT)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], "calibration_missed_rejection", report)


if __name__ == "__main__":
    unittest.main()
