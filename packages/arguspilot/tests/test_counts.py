"""The count contract and the registration check (PUB-1a; plan 4.3 R11, table 5 #22).

A count script is registered only after it counts the control corpus the way the
corpus says it should; a count that names no script is refused; a project's own
count is checked against that script's run on the project's own rows.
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
WRONG = (CORPUS / "wrong_duplicate.py", CORPUS / "wrong_contrary.py",
         CORPUS / "wrong_sum.py", CORPUS / "wrong_category.py")


def run_counts(*args, cwd=None):
    with tempfile.TemporaryDirectory(prefix="counts-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(COUNTS), *args],
                              cwd=cwd or scratch, env=env, capture_output=True,
                              text=True, timeout=600)


def report(completed):
    text = (completed.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report on stdout: %r / %r"
                             % (text[-600:], (completed.stderr or "")[-600:]))


class Base(unittest.TestCase):
    def folder(self):
        return Path(tempfile.mkdtemp(prefix="counts-out-"))


def corpus_copy(destination, rows):
    """A corpus of the given rows, with the answer a careful reader gives it."""
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "rows.jsonl").write_text(rows, encoding="utf-8", newline="\n")
    (destination / "classes.txt").write_text("unit\n", encoding="utf-8", newline="\n")
    expected = {"schema": "bvh.counts.expected/1", "classes": ["unit"],
                "rows": 1, "per_class": {"unit": 1}, "total": 1,
                "duplicate": 0, "contrary": 0, "unclassifiable": 0}
    (destination / "expected.json").write_text(json.dumps(expected), encoding="utf-8")
    return destination


class Registration(Base):
    def test_a_script_that_mis_totals_the_corpus_is_not_registered(self):
        # #8 (+R11): the duplicate counted twice, the contrary row dropped, the
        # rows not adding up, and a duplicate booked as contrary.
        out = self.folder()
        for script in WRONG:
            with self.subTest(script=script.name):
                register = out / (script.stem + ".json")
                got = run_counts("--corpus", str(CORPUS), "--script", str(script),
                                 "--register", str(register))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                answer = report(got)
                self.assertEqual(answer["code"], "count_mis_total")
                self.assertFalse(answer["registered"])
                self.assertFalse(register.exists(),
                                 "a mis-totalling script was registered")
        good = out / "good.json"
        got = run_counts("--corpus", str(CORPUS), "--script", str(GOOD),
                         "--register", str(good))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        row = json.loads(good.read_text(encoding="utf-8"))
        self.assertEqual(row["schema"], "bvh.counts.registration/1")
        self.assertEqual(row["per_class"], {"integration": 1, "unit": 2})

    def test_a_count_without_a_script_is_rejected(self):
        # #9: a typed total that no script measured is a number, not a count.
        out = self.folder()
        record = out / "count.json"
        record.write_text(json.dumps({"schema": "bvh.counts.record/1",
                                      "total": 3,
                                      "per_class": {"unit": 2, "integration": 1}}),
                          encoding="utf-8")
        register = out / "registered.json"
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(register))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_script_missing")
        self.assertFalse(register.exists())

    def test_a_projects_own_count_is_checked_against_its_script(self):
        # B6: the corpus proves the script; the project's rows are what is counted.
        out = self.folder()
        rows = out / "project.jsonl"
        rows.write_text(
            '{"id": "p1", "class": "unit", "result": "pass"}\n'
            '{"id": "p2", "class": "unit", "result": "pass"}\n'
            '{"id": "p3", "class": "integration", "result": "fail"}\n'
            '{"id": "p1", "class": "unit", "result": "pass"}\n', encoding="utf-8")
        record = out / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1",
            "script": {"path": str(GOOD)},
            "rows": str(rows),
            "classes": ["unit", "integration"],
            "total": 3, "per_class": {"unit": 2, "integration": 1}}),
            encoding="utf-8")
        registered = out / "registered.json"
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(registered))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        row = json.loads(registered.read_text(encoding="utf-8"))
        self.assertEqual(row["total"], 3, "the project's own total, not the corpus's")
        self.assertEqual(row["rows"], 4)
        self.assertEqual(row["duplicate"], 1)
        self.assertEqual(row["counted"]["rows"], str(rows))


class Contract(Base):
    def test_the_corpus_must_hold_a_duplicate_a_contrary_and_an_unclassifiable_row(self):
        # B8: the tool itself demands a corpus that can tell miscounting apart.
        thin = corpus_copy(self.folder() / "thin",
                           '{"id": "c1", "class": "unit", "result": "pass"}\n')
        got = run_counts("--corpus", str(thin), "--script", str(GOOD),
                         "--register", str(self.folder() / "row.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_corpus_unfit")
        self.assertFalse(answer["registered"])

    def test_the_control_corpus_itself_adds_up(self):
        expected = json.loads((CORPUS / "expected.json").read_text(encoding="utf-8"))
        for shape in ("duplicate", "contrary", "unclassifiable"):
            self.assertGreaterEqual(expected[shape], 1, shape)
        accounted = (expected["duplicate"] + expected["contrary"]
                     + expected["unclassifiable"] + expected["total"])
        self.assertEqual(accounted, expected["rows"])
        self.assertEqual(expected["classes"],
                         (CORPUS / "classes.txt").read_text(encoding="utf-8").split())

    def test_a_relative_corpus_path_is_resolved_before_the_child_runs(self):
        # B7: the child runs in its own cwd; a relative path must still work.
        relative = os.path.relpath(str(CORPUS), str(PKG))
        got = run_counts("--corpus", relative, "--script", str(GOOD),
                         cwd=str(PKG))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(report(got)["registered"])

    def test_a_script_answering_nonsense_is_a_typed_refusal(self):
        # B8: an answer that is not a count is refused by name, not a crash.
        out = self.folder()
        for body in ('{"rows": 8, "per_class": {"unit": "two"}, "duplicate": 2,'
                     ' "contrary": 1, "unclassifiable": 2, "total": 3}',
                     '{"rows": 8, "per_class": [], "duplicate": 2,'
                     ' "contrary": 1, "unclassifiable": 2, "total": 3}',
                     '{"rows": 8, "per_class": {}, "duplicate": "two",'
                     ' "contrary": 1, "unclassifiable": 2, "total": 3}'):
            with self.subTest(body=body[:40]):
                script = out / "odd.py"
                script.write_text(
                    "import sys\nprint(%r)\n" % body, encoding="utf-8")
                got = run_counts("--corpus", str(CORPUS), "--script", str(script),
                                 "--register", str(out / "row.json"))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                self.assertEqual(report(got)["code"], "count_script_failed")

    def test_a_record_whose_total_disagrees_with_its_script_is_refused(self):
        out = self.folder()
        record = out / "count.json"
        record.write_text(json.dumps({
            "schema": "bvh.counts.record/1", "total": 6,
            "per_class": {"unit": 3, "integration": 3},
            "script": {"path": str(GOOD)}}), encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(out / "registered.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("total", answer["detail"])

    def test_a_record_with_a_total_and_no_split_is_refused(self):
        out = self.folder()
        record = out / "count.json"
        record.write_text(json.dumps({"schema": "bvh.counts.record/1",
                                      "total": 3,
                                      "script": {"path": str(GOOD)}}),
                          encoding="utf-8")
        got = run_counts("--corpus", str(CORPUS), "--record", str(record),
                         "--register", str(out / "registered.json"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "count_mis_total")
        self.assertIn("per_class", answer["detail"])

    def test_a_script_that_does_not_answer_is_not_registered(self):
        with tempfile.TemporaryDirectory(prefix="counts-run-") as scratch:
            raised = Path(scratch, "raised.py")
            raised.write_text("raise SystemExit('no answer at all')\n",
                              encoding="utf-8")
            right = Path(scratch, "right_but_failed.py")
            right.write_text(
                "import json, os, sys\n"
                "sys.path.insert(0, %r)\n"
                "import count_rows\n"
                "classes = [line.strip() for line in open(sys.argv[2],"
                " encoding='utf-8') if line.strip()]\n"
                "print(json.dumps(count_rows.tally(sys.argv[1], classes),"
                " sort_keys=True))\n"
                "sys.exit(3)\n" % str(CORPUS), encoding="utf-8")
            out = self.folder()
            for script in (raised, right):
                with self.subTest(script=script.name):
                    register = out / (script.stem + ".json")
                    got = run_counts("--corpus", str(CORPUS), "--script",
                                     str(script), "--register", str(register))
                    self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                    self.assertEqual(report(got)["code"], "count_script_failed")
                    self.assertFalse(register.exists())


if __name__ == "__main__":
    unittest.main()
