"""The count contract and the registration check (PUB-1a; plan 4.3 R11, table 5 #22).

A count script is registered only after it returns the control corpus's known
per-class totals; a count that names no script is refused. Every case drives the
shipped command line.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
CORPUS = HERE / "fixtures" / "count-corpus"
COUNTS = PKG / "counts.py"
GOOD = CORPUS / "count_rows.py"
WRONG_DUPLICATE = CORPUS / "wrong_duplicate.py"
WRONG_CONTRARY = CORPUS / "wrong_contrary.py"
WRONG_SUM = CORPUS / "wrong_sum.py"
WRONG_CATEGORY = CORPUS / "wrong_category.py"


def run_counts(*args):
    with tempfile.TemporaryDirectory(prefix="counts-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(COUNTS), *args], cwd=scratch,
                              env=env, capture_output=True, text=True, timeout=300)


def report(completed):
    text = (completed.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report on stdout: %r / %r"
                             % (text[-600:], (completed.stderr or "")[-600:]))


class Registration(unittest.TestCase):
    def test_a_script_that_mis_totals_the_corpus_is_not_registered(self):
        # #8 (+R11): the duplicate counted twice, and the contrary row dropped.
        with tempfile.TemporaryDirectory(prefix="counts-out-") as out:
            for script in (WRONG_DUPLICATE, WRONG_CONTRARY, WRONG_SUM,
                           WRONG_CATEGORY):
                with self.subTest(script=script.name):
                    register = Path(out, script.stem + ".json")
                    got = run_counts("--corpus", str(CORPUS), "--script", str(script),
                                     "--register", str(register))
                    self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                    answer = report(got)
                    self.assertEqual(answer["code"], "count_mis_total")
                    self.assertFalse(answer["registered"])
                    self.assertFalse(register.exists(),
                                     "a mis-totalling script was registered")
            # the same check must register the script that answers correctly
            good = Path(out, "good.json")
            got = run_counts("--corpus", str(CORPUS), "--script", str(GOOD),
                             "--register", str(good))
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            self.assertTrue(good.exists())
            row = json.loads(good.read_text(encoding="utf-8"))
            self.assertEqual(row["schema"], "bvh.counts.registration/1")
            self.assertEqual(row["per_class"], {"integration": 1, "unit": 2})

    def test_a_count_without_a_script_is_rejected(self):
        # #9: a typed total that no script measured is a number, not a count.
        with tempfile.TemporaryDirectory(prefix="counts-out-") as out:
            record = Path(out, "count.json")
            record.write_text(json.dumps({"schema": "bvh.counts.record/1",
                                          "total": 3,
                                          "per_class": {"unit": 2,
                                                        "integration": 1}}),
                              encoding="utf-8")
            register = Path(out, "registered.json")
            got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                             "--register", str(register))
            self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
            answer = report(got)
            self.assertEqual(answer["code"], "count_script_missing")
            self.assertFalse(answer["registered"])
            self.assertFalse(register.exists())


class Contract(unittest.TestCase):
    def test_the_control_corpus_holds_a_duplicate_a_contrary_and_an_unclassifiable_row(self):
        expected = json.loads((CORPUS / "expected.json").read_text(encoding="utf-8"))
        self.assertEqual(expected["schema"], "bvh.counts.expected/1")
        for part in ("duplicate", "contrary", "unclassifiable"):
            self.assertGreaterEqual(expected[part], 1, part)
        accounted = (expected["duplicate"] + expected["contrary"]
                     + expected["unclassifiable"] + expected["total"])
        self.assertEqual(accounted, expected["rows"],
                         "every row of the corpus is accounted exactly once")
        self.assertEqual(expected["total"], sum(expected["per_class"].values()))

    def test_a_record_whose_total_disagrees_with_its_script_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="counts-out-") as out:
            record = Path(out, "count.json")
            record.write_text(json.dumps({
                "schema": "bvh.counts.record/1",
                "total": 6,
                "per_class": {"unit": 3, "integration": 3},
                "script": {"path": str(GOOD)}}), encoding="utf-8")
            got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                             "--register", str(Path(out, "registered.json")))
            self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
            answer = report(got)
            self.assertEqual(answer["code"], "count_mis_total")
            self.assertIn("total", answer["detail"])

    def test_a_record_with_its_script_and_the_corpus_totals_is_registered(self):
        with tempfile.TemporaryDirectory(prefix="counts-out-") as out:
            record = Path(out, "count.json")
            record.write_text(json.dumps({
                "schema": "bvh.counts.record/1",
                "total": 3,
                "per_class": {"unit": 2, "integration": 1},
                "script": {"path": str(GOOD)}}), encoding="utf-8")
            registered = Path(out, "registered.json")
            got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                             "--register", str(registered))
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            answer = report(got)
            self.assertTrue(answer["registered"])
            row = json.loads(registered.read_text(encoding="utf-8"))
            self.assertEqual(row["rows"], 8)
            self.assertEqual(row["contrary"], 1)

    def test_a_record_with_a_total_and_no_split_is_refused(self):
        # #9: a split the script did not produce cannot be checked against the corpus.
        with tempfile.TemporaryDirectory(prefix="counts-out-") as out:
            record = Path(out, "count.json")
            record.write_text(json.dumps({"schema": "bvh.counts.record/1",
                                          "total": 3,
                                          "script": {"path": str(GOOD)}}),
                              encoding="utf-8")
            got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                             "--register", str(Path(out, "registered.json")))
            self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
            answer = report(got)
            self.assertEqual(answer["code"], "count_mis_total")
            self.assertIn("per_class", answer["detail"])

    def test_a_script_that_does_not_answer_is_not_registered(self):
        with tempfile.TemporaryDirectory(prefix="counts-run-") as scratch:
            raised = Path(scratch, "raised.py")
            raised.write_text("raise SystemExit('no answer at all')\n", encoding="utf-8")
            right = Path(scratch, "right_but_failed.py")
            right.write_text(
                "import json, os, sys\n"
                "sys.path.insert(0, %r)\n"
                "import count_rows\n"
                "folder = sys.argv[1]\n"
                "classes = json.load(open(os.path.join(folder, 'expected.json'),"
                " encoding='utf-8'))['classes']\n"
                "print(json.dumps(count_rows.tally(os.path.join(folder,"
                " 'rows.jsonl'), classes), sort_keys=True))\n"
                "sys.exit(3)\n" % str(CORPUS), encoding="utf-8")
            with tempfile.TemporaryDirectory(prefix="counts-out-") as out:
                for script in (raised, right):
                    with self.subTest(script=script.name):
                        register = Path(out, script.stem + ".json")
                        got = run_counts("--corpus", str(CORPUS), "--script",
                                         str(script), "--register", str(register))
                        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                        self.assertEqual(report(got)["code"], "count_script_failed")
                        self.assertFalse(register.exists())


if __name__ == "__main__":
    unittest.main()
