#!/usr/bin/env python3
"""`run_report` answers with unittest's own run, and writes what unittest does not.

The throw-away suites below are built in a temp tree: every kind of result, an
inherited test, a module that will not load, two suites with the same class name,
a console without UTF-8, and a process killed in the middle. Each case is the
behaviour a reader of the report depends on; the report of a run is compared with
`python -m unittest discover` itself, not with a copy of its wording.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.runner
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRIPT = ROOT / "scripts" / "run_report.py"
KINDS = '''import unittest


class Kinds(unittest.TestCase):
    def test_pass(self):
        pass

    def test_fail(self):
        self.assertEqual(1, 2, "one is not two")

    def test_error(self):
        raise RuntimeError("boom")

    @unittest.skip("not today")
    def test_skip(self):
        pass

    def test_subtest(self):
        for n in (1, 2):
            with self.subTest(n=n):
                self.assertEqual(n, 1)

    @unittest.expectedFailure
    def test_expected(self):
        self.fail("expected")

    @unittest.expectedFailure
    def test_unexpected(self):
        pass
'''
KIND_RESULTS = {"test_pass": "pass", "test_fail": "fail", "test_error": "error",
                "test_skip": "skipped", "test_subtest": "fail",
                "test_expected": "pass", "test_unexpected": "fail"}
INHERIT = '''import unittest


class Base(unittest.TestCase):
    def test_inherited(self):
        pass
'''
CHILD = '''import unittest
from base_mod import Base


class Child(Base):
    def test_own(self):
        pass
'''
SAME = '''import unittest


class Same(unittest.TestCase):
    def test_same(self):
        pass
'''
NON_ASCII = '''import unittest


class \u00dcn\u00efcode(unittest.TestCase):
    def test_r\u00e9sum\u00e9(self):
        self.fail("caf\u00e9")

    def test_ok(self):
        pass
'''
SLOW = '''import time
import unittest


class Slow(unittest.TestCase):
    def test_a_quick(self):
        pass

    def test_b_slow(self):
        time.sleep(60)
'''
SUBTEST_SKIP = '''import unittest


class A(unittest.TestCase):
    def test_subskip(self):
        with self.subTest(i=1):
            self.skipTest("x")

    def test_subskip_and_fail(self):
        with self.subTest(i=1):
            self.skipTest("x")
        with self.subTest(i=2):
            self.assertEqual(1, 2)
'''
OUTSIDE = '''import unittest


class Base(unittest.TestCase):
    def test_foreign(self):
        pass
'''
FOREIGN = '''import os
import sys
import unittest

sys.path.insert(0, os.environ["BVH_OUTSIDE"])
from outside_helper import Base


class Child(Base):
    def test_own(self):
        pass
'''


def tree(files):
    base = Path(tempfile.mkdtemp(prefix="run-report-"))
    for name, text in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return base


def program(argv, cwd, console=None, extra=None):
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    if console:
        env["PYTHONIOENCODING"] = console
    if extra:
        env.update(extra)
    return subprocess.run([sys.executable, str(SCRIPT)] + [str(a) for a in argv],
                          cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=600)


def plain(argv, cwd, console=None):
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    if console:
        env["PYTHONIOENCODING"] = console
    return subprocess.run([sys.executable] + [str(a) for a in argv], cwd=str(cwd),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=600)


def untimed(text):
    return re.sub(r"(Ran \d+ tests? in )[\d.]+s", r"\1T s", text)


def report(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def awaited_report(path, tries=80):
    """A report that is being replaced as it is read is read again, not guessed at."""
    for attempt in range(tries):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if attempt == tries - 1:
                raise
            time.sleep(0.05)


def load_module():
    spec = importlib.util.spec_from_file_location("run_report_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SameAsUnittest(unittest.TestCase):
    def test_the_totals_the_text_and_the_exit_code_are_unittest_own(self):
        base = tree({"tests/test_kinds.py": KINDS})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        theirs = plain(["-m", "unittest", "discover", "-s", "tests"], base)
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertEqual(untimed(ours.stderr), untimed(theirs.stderr))
        self.assertEqual(ours.stdout, theirs.stdout)
        self.assertIn("Ran 7 tests in ", ours.stderr)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "complete")
        self.assertEqual(document["exit_code"], theirs.returncode)
        found = {name.rsplit(".", 1)[1]: row["result"]
                 for name, row in document["tests"].items()}
        self.assertEqual(found, KIND_RESULTS)
        for name, row in document["tests"].items():
            self.assertTrue(name.startswith("tests/test_kinds.py::Kinds."), name)
            self.assertIsInstance(row["seconds"], float)

    def test_a_module_that_will_not_load_and_a_failing_setUpModule_keep_their_rows(self):
        base = tree({"tests/test_broken.py": "import unittest\n\ndef oops(:\n    pass\n",
                     "tests/test_fine.py": SAME,
                     "tests/test_mod.py": SAME + "\n\ndef setUpModule():\n"
                                                  "    raise RuntimeError('no')\n"})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        theirs = plain(["-m", "unittest", "discover", "-s", "tests"], base)
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertNotEqual(ours.returncode, 0)
        document = report(base / "r.json")
        rows = {name: row["result"] for name, row in document["tests"].items()}
        self.assertEqual(rows["tests/test_broken.py::test_broken"], "error")
        self.assertEqual(rows["tests/test_mod.py::test_mod.setUpModule"], "error")
        self.assertEqual(rows["tests/test_fine.py::Same.test_same"], "pass")
        self.assertEqual(document["exit_code"], theirs.returncode)


class SubTest(unittest.TestCase):
    def test_a_skip_inside_a_subtest_keeps_the_test_s_own_row(self):
        base = tree({"tests/test_x.py": SUBTEST_SKIP})
        outcome = program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(outcome.returncode, 1, outcome.stderr)
        rows = {name: row["result"]
                for name, row in report(base / "r.json")["tests"].items()}
        self.assertEqual(rows, {"tests/test_x.py::A.test_subskip": "skipped",
                                "tests/test_x.py::A.test_subskip_and_fail": "fail"})
        self.assertNotIn("_SubTest", " ".join(rows))


class SafetyNet(unittest.TestCase):
    def test_a_started_test_that_no_answer_named_is_an_error(self):
        module = load_module()
        result = module._Record(unittest.runner._WritelnDecorator(io.StringIO()), True, 1)
        result.paths = module._Paths(str(ROOT), "scripts/tests")
        result.rows = {}

        class Unreported(unittest.TestCase):
            def test_never_reported(self):
                pass

        result.startTest(Unreported("test_never_reported"))
        self.assertEqual(result.rows, {})
        result.finish()
        self.assertEqual(list(result.rows),
                         ["scripts/tests/test_run_report.py::Unreported.test_never_reported"])
        self.assertEqual(result.rows[list(result.rows)[0]]["result"], "error")

    def test_a_test_whose_file_lies_outside_the_root_is_refused_by_name(self):
        outside = tree({"outside_helper.py": OUTSIDE})
        base = tree({"tests/test_foreign.py": FOREIGN})
        outcome = program(["run", "--suite", "tests", "--out", "r.json"], base, None,
                          {"BVH_OUTSIDE": str(outside)})
        self.assertEqual(outcome.returncode, 2, outcome.stderr)
        self.assertEqual(json.loads(outcome.stdout)["refused"], "test_outside_root")
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertNotIn("outside_helper", " ".join(document["tests"]))


class Killed(unittest.TestCase):
    def test_a_run_that_dies_leaves_incomplete_behind(self):
        base = tree({"tests/test_slow.py": SLOW})
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "run", "--suite", "tests", "--out", "r.json"],
            cwd=str(base), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if (base / "r.json").exists():
                    try:
                        if awaited_report(base / "r.json")["tests"]:
                            break
                    except (OSError, ValueError):
                        pass
                time.sleep(0.05)
            document = awaited_report(base / "r.json")
            self.assertEqual(document["status"], "incomplete")
            self.assertIn("tests/test_slow.py::Slow.test_a_quick", document["tests"])
        finally:
            process.kill()
            process.wait(timeout=60)
        self.assertEqual(awaited_report(base / "r.json")["status"], "incomplete")


class Identity(unittest.TestCase):
    def test_an_inherited_test_names_its_concrete_class_and_its_file(self):
        base = tree({"tests/base_mod.py": INHERIT, "tests/test_inh.py": CHILD})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        rows = report(base / "r.json")["tests"]
        self.assertEqual(rows["tests/test_inh.py::Child.test_inherited"]["result"], "pass")
        self.assertEqual(rows["tests/test_inh.py::Child.test_own"]["result"], "pass")

    def test_a_tree_without_the_script_runs_from_outside(self):
        base = tree({"tests/test_shadow.py": (
            "import os, sys, unittest\n\n"
            "class Where(unittest.TestCase):\n"
            "    def test_the_tree_runs_and_its_own_scripts_do_not(self):\n"
            "        self.assertEqual(os.getcwd(), os.environ['BVH_ROOT'])\n"
            "        here = os.path.abspath(os.environ['BVH_SCRIPT_DIR'])\n"
            "        self.assertNotIn(here, [os.path.abspath(p) for p in sys.path if p])\n"),
            "tests/helper.py": "VALUE = 7\n",
            "tests/test_uses_helper.py": (
                "import unittest\nfrom helper import VALUE\n\n"
                "class Uses(unittest.TestCase):\n"
                "    def test_the_tree_s_own_module_is_imported(self):\n"
                "        self.assertEqual(VALUE, 7)\n")})
        outside = Path(tempfile.mkdtemp(prefix="run-report-cwd-"))
        env = {"BVH_ROOT": str(base), "BVH_SCRIPT_DIR": str(SCRIPT.parent)}
        outcome = program(["run", "--root", str(base), "--suite", "tests",
                           "--out", str(outside / "r.json")], outside, None, env)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        rows = report(outside / "r.json")["tests"]
        self.assertEqual(sorted(rows), ["tests/test_shadow.py::Where."
                                        "test_the_tree_runs_and_its_own_scripts_do_not",
                                        "tests/test_uses_helper.py::Uses."
                                        "test_the_tree_s_own_module_is_imported"])


class EqualClassNames(unittest.TestCase):
    def test_two_suites_with_one_class_name_keep_their_own_ids(self):
        base = tree({"a/tests/test_same.py": SAME, "b/tests/test_same.py": SAME,
                     "m.json": json.dumps({"schema": "bvh.ab.manifest/1",
                                           "suites": ["a/tests", "b/tests"],
                                           "outputs": ["r.json"]})})
        (base / "reports").mkdir()
        (base / "out").mkdir()
        for suite in ("a/tests", "b/tests"):
            outcome = program(["run", "--suite", suite, "--out",
                               "reports/%s.json" % suite.replace("/", "__")], base)
            self.assertEqual(outcome.returncode, 0, outcome.stderr)
        outcome = program(["join", "--manifest", "m.json", "--suites", "reports",
                           "--outputs", "out", "--run-id", "7", "--attempt", "1",
                           "--sha", "HEAD", "--root", ROOT, "--out", "rep.json"], base)
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        document = report(base / "rep.json")
        self.assertEqual(document["status"], "complete")
        self.assertEqual(sorted(document["tests"]),
                         ["a/tests/test_same.py::Same.test_same",
                          "b/tests/test_same.py::Same.test_same"])


class Console(unittest.TestCase):
    def test_non_ascii_survives_a_console_without_utf8(self):
        base = tree({"tests/test_uni.py": NON_ASCII})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base, "cp1252")
        theirs = plain(["-m", "unittest", "discover", "-s", "tests"], base, "cp1252")
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertNotEqual(ours.returncode, 0)
        rows = {name: row["result"] for name, row in report(base / "r.json")["tests"].items()}
        self.assertEqual(rows, {"tests/test_uni.py::\u00dcn\u00efcode.test_ok": "pass",
                                "tests/test_uni.py::\u00dcn\u00efcode.test_r\u00e9sum\u00e9":
                                    "fail"})


class Join(unittest.TestCase):
    def setUp(self):
        self.base = tree({"m.json": json.dumps({"schema": "bvh.ab.manifest/1",
                                                "suites": ["a/tests"],
                                                "outputs": ["r.json"]}),
                          "reports/a__tests.json": json.dumps(
                              {"schema": "bvh.run.suite/1", "suite": "a/tests",
                               "status": "complete",
                               "tests": {"a/tests/test_a.py::A.test_a": "pass"}})})
        (self.base / "out").mkdir()
        self.module = load_module()

    def answer(self, *argv):
        out = io.StringIO()
        previous = os.getcwd()
        os.chdir(self.base)
        try:
            with contextlib.redirect_stdout(out):
                code = self.module.main(["join", "--suites", "reports", "--outputs",
                                         "out", "--run-id", "9", "--attempt", "1",
                                         "--root", str(ROOT)] + list(argv))
        finally:
            os.chdir(previous)
        return code, json.loads(out.getvalue())

    def refusal(self, code, *argv):
        status, document = self.answer(*argv)
        self.assertEqual(status, 2, document)
        self.assertEqual(document["refused"], code)
        self.assertEqual(document["code"], code)

    def test_an_absent_manifest_is_refused(self):
        self.refusal("manifest_missing", "--manifest", "nope.json",
                     "--sha", "HEAD", "--out", "r.json")

    def test_a_manifest_that_is_not_one_is_refused(self):
        (self.base / "bad.json").write_text("{}", encoding="utf-8")
        self.refusal("manifest_invalid", "--manifest", "bad.json",
                     "--sha", "HEAD", "--out", "r.json")

    def test_a_report_that_is_not_one_is_refused(self):
        (self.base / "reports/a__tests.json").write_text(json.dumps(
            {"schema": "bvh.run.suite/1", "suite": "a/tests", "status": "complete",
             "tests": {"x": "maybe"}}), encoding="utf-8")
        self.refusal("report_invalid", "--manifest", "m.json",
                     "--sha", "HEAD", "--out", "r.json")

    def test_a_report_of_another_suite_is_refused(self):
        (self.base / "reports/a__tests.json").write_text(json.dumps(
            {"schema": "bvh.run.suite/1", "suite": "b/tests", "status": "complete",
             "tests": {}}), encoding="utf-8")
        self.refusal("report_suite_differs", "--manifest", "m.json",
                     "--sha", "HEAD", "--out", "r.json")

    def test_an_outputs_folder_that_is_not_there_is_refused(self):
        self.refusal("outputs_missing", "--manifest", "m.json", "--sha", "HEAD",
                     "--outputs", "nowhere", "--out", "r.json")

    def test_a_commit_that_this_tree_does_not_have_is_refused(self):
        self.refusal("sha_invalid", "--manifest", "m.json", "--sha", "0" * 40,
                     "--out", "r.json")

    def test_an_attempt_that_is_not_a_count_is_refused(self):
        self.refusal("argument_invalid", "--manifest", "m.json", "--sha", "HEAD",
                     "--attempt", "0", "--out", "r.json")

    def test_the_report_has_the_page_s_fields_and_computed_hashes(self):
        status, _ = self.answer("--manifest", "m.json", "--sha", "HEAD",
                                "--out", "rep.json")
        self.assertEqual(status, 0)
        document = report(self.base / "rep.json")
        self.assertEqual(list(document), ["run_id", "attempt", "sha", "tree_sha",
                                          "manifest_sha256", "status", "tests",
                                          "outputs"])
        self.assertEqual(document["tests"], {"a/tests/test_a.py::A.test_a": "pass"})
        self.assertEqual(document["outputs"], "out/")
        tree = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify",
                               document["sha"] + "^{tree}"],
                              capture_output=True, text=True, timeout=300).stdout.strip()
        self.assertEqual(document["tree_sha"], tree)
        digest = hashlib.sha256((self.base / "m.json").read_bytes()).hexdigest()
        self.assertEqual(document["manifest_sha256"], digest)

    def test_one_suite_without_a_finished_report_makes_it_incomplete(self):
        (self.base / "m.json").write_text(json.dumps(
            {"schema": "bvh.ab.manifest/1", "suites": ["a/tests", "b/tests"],
             "outputs": ["r.json"]}), encoding="utf-8")
        status, answer = self.answer("--manifest", "m.json", "--sha", "HEAD",
                                     "--out", "rep.json")
        self.assertEqual(status, 1)
        self.assertEqual(answer["status"], "incomplete")
        self.assertEqual(report(self.base / "rep.json")["status"], "incomplete")


class RealTree(unittest.TestCase):
    def test_the_ids_are_the_tests_the_loader_counts(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import count_tests as counter
        suite = "harnesses/kimi-code/wirewatch/tests"
        expected = counter.Reader(ROOT).suite(suite)
        out = Path(tempfile.mkdtemp(prefix="run-report-real-")) / "r.json"
        outcome = program(["run", "--root", str(ROOT), "--suite", suite,
                           "--out", str(out)], ROOT)
        document = report(out)
        ids = sorted(name for name in document["tests"]
                     if Path(name.split("::", 1)[0]).name.startswith("test"))
        if len(ids) != expected:
            self.fail("%s: the loader counts %d tests, the run reported %d; "
                      "the run's ids are %s" % (suite, expected, len(ids), ids))
        self.assertEqual(len(ids), expected)
        self.assertEqual(document["status"], "complete")


class Ci(unittest.TestCase):
    def test_the_suite_step_writes_a_report_and_the_job_keeps_it(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/run_report.py run --suite $s --out $report", text)
        self.assertNotIn("python -m unittest discover", text)
        lines = [line.rstrip() for line in text.splitlines()]
        upload = [index for index, line in enumerate(lines)
                  if "actions/upload-artifact@" in line]
        self.assertEqual(len(upload), 1, upload)
        step = lines[:upload[0] + 1]
        start = max(index for index, line in enumerate(step) if line.lstrip().startswith("- "))
        block = lines[start:upload[0] + 1]
        self.assertRegex(block[-1], r"^        uses: actions/upload-artifact@[0-9a-f]{40} # v4\.")
        self.assertIn("        if: always()", block)
        self.assertFalse([line for line in lines[upload[0] + 1:]
                          if line.lstrip().startswith("- ")], "the upload is the last step")
        sys.path.insert(0, str(ROOT / "core"))
        import rule_register
        _values, problems = rule_register.evaluate_ci(rule_register.parse_ci(text))
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
