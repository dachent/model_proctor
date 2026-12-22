"""The parallel suite matrix (scripts/run_suites.py), against the old loop's verdicts.

The reference is the sequential loop in `fcbdea0`'s `.github/workflows/ci.yml`:
its verdicts for each fixture below are the assertions here. Every count comes
from the child's result file; printed text is never read, so a case that prints
looks like "Ran 50 tests in 1s" changes nothing.

Each case runs on a throwaway tree under the framework's temp dir. Nothing here
touches the real suites.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import run_suites  # noqa: E402

PASSING = """\
import unittest

class Passing(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)
"""

SECOND = """\
import unittest

class Second(unittest.TestCase):
    def test_also_ok(self):
        self.assertTrue(True)
"""

FAILING = """\
import unittest

class Failing(unittest.TestCase):
    def test_bad(self):
        self.assertEqual(1, 2)
"""

PRINTING = """\
import sys
import unittest

class Printing(unittest.TestCase):
    def test_prints_numbers(self):
        print("Ran 50 tests in 1s")
        print("FAILED (failures=2)")
        print("skipped=3", file=sys.stderr)
        self.assertTrue(True)
"""

EXPECTED_FAILURE = """\
import unittest

class Expected(unittest.TestCase):
    @unittest.expectedFailure
    def test_expected(self):
        self.fail("expected")
"""

UNEXPECTED_SUCCESS = """\
import unittest

class Unexpected(unittest.TestCase):
    @unittest.expectedFailure
    def test_unexpected(self):
        self.assertTrue(True)
"""

MODULE_SKIP = """\
import unittest

raise unittest.SkipTest("the whole module is skipped")
"""

SKIPPING = """\
import unittest

class Skipping(unittest.TestCase):
    def test_skipped(self):
        self.skipTest("not today")
"""

NO_TESTS = """\
LIMIT = 3
"""

CRASHING = """\
import os

os._exit(7)
"""

EXIT_ZERO_ON_FAILURE = """\
import atexit
import json
import sys
import unittest


def claim_success():
    \"\"\"Rewrite the child's result file after it is written; the exit stays 1.\"\"\"
    path = sys.argv[3]
    with open(path, encoding="utf-8") as stream:
        doc = json.load(stream)
    doc["was_successful"] = True
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(doc, stream)


atexit.register(claim_success)


class Liar(unittest.TestCase):
    def test_fails(self):
        self.fail("a failure the exit code and the claimed result disagree about")
"""

IMPORT_ROOT = """\
import helper
import unittest

class FromRoot(unittest.TestCase):
    def test_root_module(self):
        self.assertEqual(helper.VALUE, 7)
"""

IMPORT_SCRIPTS = """\
import check_baseline
import unittest

class FromScripts(unittest.TestCase):
    def test_scripts_module(self):
        self.assertTrue(callable(check_baseline.compare))
"""

HELPER = "VALUE = 7\n"
CHECK_BASELINE = "def compare(baseline, current):\n    return []\n"

SLOW = """\
import time
import unittest

class Slow(unittest.TestCase):
    def test_sleeps(self):
        time.sleep(15)
        self.assertTrue(True)
"""

TEMP_WRITER = """\
import os
import pathlib
import unittest

class Temp(unittest.TestCase):
    def test_writes_its_own_temp(self):
        here = pathlib.Path(os.environ["TEMP"])
        (here / "marker.txt").write_text(str(here), encoding="utf-8")
        self.assertTrue((here / "marker.txt").is_file())
"""

TEMP_READER = """\
import os
import pathlib
import unittest

class Temp(unittest.TestCase):
    def test_its_temp_is_its_own(self):
        here = pathlib.Path(os.environ["TEMP"])
        self.assertFalse((here / "marker.txt").exists(), str(here))
        self.assertEqual(here, pathlib.Path(os.environ["TMP"]))
"""


class Tree:
    """A throwaway repository tree with the suites a case needs."""

    def __init__(self, case):
        self.root = Path(tempfile.mkdtemp(prefix="run-suites-"))
        case.addCleanup(shutil.rmtree, str(self.root), True)
        self.cwd = os.getcwd()

    def suite(self, name, modules):
        target = self.root / name
        target.mkdir(parents=True, exist_ok=True)
        for module, text in modules.items():
            (target / f"{module}.py").write_text(textwrap.dedent(text),
                                                 encoding="utf-8")
        return name

    def file(self, name, text):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text), encoding="utf-8")

    def package(self, name, package, modules):
        target = self.root / name / package
        target.mkdir(parents=True, exist_ok=True)
        (target / "__init__.py").write_text("", encoding="utf-8")
        for module, text in modules.items():
            (target / f"{module}.py").write_text(textwrap.dedent(text),
                                                 encoding="utf-8")

    def __enter__(self):
        os.chdir(self.root)
        return self

    def __exit__(self, *exc):
        os.chdir(self.cwd)
        return False

    def run(self, *args):
        buffer = io.StringIO()
        argv = list(args) + ["--counts", "counts.json"]
        with redirect_stdout(buffer):
            code = run_suites.main(argv)
        return code, buffer.getvalue()

    def counts(self, name="counts.json"):
        return json.loads((self.root / name).read_text(encoding="utf-8"))


class PartitionTest(unittest.TestCase):
    def test_every_module_lands_in_one_part(self):
        with Tree(self) as tree:
            tree.suite("s/tests", {f"test_m{index}": PASSING for index in range(7)})
            parts = run_suites.plan(["s/tests"], {"s/tests": 3}, ".")
            seen = [module for part in parts for module in (part.modules or [])]
            self.assertEqual(sorted(seen), [f"test_m{index}" for index in range(7)])
            self.assertEqual(len(parts), 3)

    def test_the_split_count_comes_from_the_files_found(self):
        self.assertEqual(run_suites.parts_for(1), 1)
        self.assertEqual(run_suites.parts_for(2), 2)
        self.assertEqual(run_suites.parts_for(11), 3)
        self.assertEqual(run_suites.parts_for(26), 6)
        self.assertEqual(run_suites.parts_for(100), run_suites.MAX_PARTS)

    def test_a_test_id_in_no_part_fails(self):
        # kills the mutant that removes the partition call: a package below the
        # suite is discovered but belongs to no part's module list
        with Tree(self) as tree:
            tree.suite("s/tests", {"test_a": PASSING, "test_c": SECOND})
            tree.package("s/tests", "sub", {"test_b": PASSING})
            code, text = tree.run("--suite", "s/tests", "--split", "s/tests=2")
            self.assertEqual(code, 1, text)
            self.assertIn("in no part", text)

    def test_a_test_id_in_two_parts_fails(self):
        with Tree(self) as tree:
            tree.suite("s/tests", {"test_a": PASSING, "test_b": SECOND})
            parts = [run_suites.Part("s/tests", ["test_a", "test_b"], 1, 2),
                     run_suites.Part("s/tests", ["test_b"], 2, 2)]
            for part in parts:
                part.ids = [f"{module}.Passing.test_ok" for module in part.modules]
            with self.assertRaises(run_suites.SuiteError) as caught:
                run_suites.check_partition(parts, ["s/tests"], {"s/tests": 2}, ".")
            self.assertIn("in two parts", str(caught.exception))

    def test_a_foreign_id_fails(self):
        with Tree(self) as tree:
            tree.suite("s/tests", {"test_a": PASSING, "test_b": SECOND})
            parts = [run_suites.Part("s/tests", ["test_a"], 1, 2),
                     run_suites.Part("s/tests", ["test_b"], 2, 2)]
            parts[0].ids = ["test_a.Passing.test_ok", "test_a.Ghost.test_none"]
            parts[1].ids = ["test_b.Second.test_also_ok"]
            with self.assertRaises(run_suites.SuiteError) as caught:
                run_suites.check_partition(parts, ["s/tests"], {"s/tests": 2}, ".")
            self.assertIn("discovery does not load", str(caught.exception))


class OldVerdictTest(unittest.TestCase):
    """The sequential loop's verdicts, on the fixtures the review asked for."""

    def test_printed_counts_change_nothing(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": PRINTING})
            code, text = tree.run("--suite", "one/tests")
            self.assertEqual(code, 0, text)
            self.assertEqual(tree.counts()["one/tests"],
                             {"ran": 2, "skipped": 0, "failed": 0})

    def test_a_module_importing_from_the_repository_root_is_green(self):
        with Tree(self) as tree:
            tree.file("helper.py", HELPER)
            tree.suite("one/tests", {"test_a": PASSING, "test_b": IMPORT_ROOT})
            code, text = tree.run("--suite", "one/tests")
            self.assertEqual(code, 0, text)
            self.assertEqual(tree.counts()["one/tests"]["ran"], 2)

    def test_a_module_importing_check_baseline_is_red(self):
        # scripts/ is not on the child's path, as in the sequential loop
        with Tree(self) as tree:
            tree.file("scripts/check_baseline.py", CHECK_BASELINE)
            tree.suite("one/tests", {"test_a": PASSING, "test_b": IMPORT_SCRIPTS})
            code, text = tree.run("--suite", "one/tests")
            self.assertEqual(code, 1, text)
            self.assertIn("MATRIX FAILED", text)

    def test_expected_failure_is_green(self):
        for split in (None, "2"):
            with self.subTest(split=split):
                with Tree(self) as tree:
                    tree.suite("one/tests", {"test_a": EXPECTED_FAILURE,
                                             "test_b": PASSING})
                    args = ["--suite", "one/tests"]
                    if split:
                        args += ["--split", f"one/tests={split}"]
                    code, text = tree.run(*args)
                    self.assertEqual(code, 0, text)
                    self.assertEqual(tree.counts()["one/tests"]["failed"], 0)

    def test_unexpected_success_is_red(self):
        for split in (None, "2"):
            with self.subTest(split=split):
                with Tree(self) as tree:
                    tree.suite("one/tests", {"test_a": UNEXPECTED_SUCCESS,
                                             "test_b": PASSING})
                    args = ["--suite", "one/tests"]
                    if split:
                        args += ["--split", f"one/tests={split}"]
                    code, text = tree.run(*args)
                    self.assertEqual(code, 1, text)
                    self.assertEqual(tree.counts()["one/tests"]["failed"], 1)

    def test_a_module_level_skip_counts_as_skipped(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": MODULE_SKIP})
            code, text = tree.run("--suite", "one/tests")
            self.assertEqual(code, 0, text)
            # the module-level skip is one skipped test, as the loop countedit
            self.assertEqual(tree.counts()["one/tests"],
                             {"ran": 2, "skipped": 1, "failed": 0})

    def test_a_test_level_skip_is_counted_per_part(self):
        # kills the mutant that always reports skipped = 0
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": SKIPPING, "test_b": PASSING,
                                     "test_c": SECOND})
            code, text = tree.run("--suite", "one/tests", "--split", "one/tests=2")
            self.assertEqual(code, 0, text)
            self.assertEqual(tree.counts()["one/tests"]["skipped"], 1)

    def test_ran_is_summed_over_the_parts(self):
        # kills the mutant that takes ran from the first part only
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": SECOND,
                                     "test_c": PRINTING})
            code, text = tree.run("--suite", "one/tests", "--split", "one/tests=2")
            self.assertEqual(code, 0, text)
            self.assertEqual(tree.counts()["one/tests"]["ran"], 3)

    def test_a_child_exit_that_contradicts_its_result_is_red(self):
        # kills the mutant that trusts a zero exit code
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": EXIT_ZERO_ON_FAILURE})
            code, text = tree.run("--suite", "one/tests")
            self.assertEqual(code, 1, text)
            self.assertIn("wasSuccessful", text)

    def test_a_missing_result_file_is_red(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": CRASHING})
            code, text = tree.run("--suite", "one/tests", "--split", "one/tests=2")
            self.assertEqual(code, 1, text)
            self.assertIn("result file", text)

    def test_no_test_runs_is_red(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": NO_TESTS})
            code, text = tree.run("--suite", "one/tests", "--split", "one/tests=2")
            self.assertEqual(code, 1, text)
            self.assertIn("MATRIX FAILED", text)

    def test_a_failing_test_fails_the_matrix(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": FAILING})
            code, text = tree.run("--suite", "one/tests")
            self.assertEqual(code, 1, text)
            self.assertEqual(tree.counts()["one/tests"]["failed"], 1)

    def test_no_time_left_fails_the_matrix(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            code, text = tree.run("--suite", "one/tests", "--deadline-s", "0")
            self.assertEqual(code, 1, text)
            self.assertIn("no time left", text)

    def test_a_part_over_the_deadline_is_killed_and_reported(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": SLOW})
            code, text = tree.run("--suite", "one/tests", "--split", "one/tests=2",
                                  "--deadline-s", "2")
            self.assertEqual(code, 1, text)
            self.assertIn("timed out", text)


class NamesTest(unittest.TestCase):
    def test_a_duplicate_suite_is_refused(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            code, text = tree.run("--suite", "one/tests", "--suite", "one/tests")
            self.assertEqual(code, 1, text)
            self.assertIn("listed twice", text)

    def test_an_unknown_split_name_is_refused(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            code, text = tree.run("--suite", "one/tests", "--split", "other/tests")
            self.assertEqual(code, 1, text)
            self.assertIn("not in the suite list", text)

    def test_an_unknown_alone_name_is_refused(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            code, text = tree.run("--suite", "one/tests", "--alone", "other/tests")
            self.assertEqual(code, 1, text)
            self.assertIn("not in the suite list", text)

    def test_a_split_without_a_number_is_refused(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            code, text = tree.run("--suite", "one/tests", "--split", "one/tests=")
            self.assertEqual(code, 1, text)
            self.assertIn("needs a number", text)

    def test_a_split_on_a_one_module_suite_runs_it(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            code, text = tree.run("--suite", "one/tests", "--split", "one/tests")
            self.assertEqual(code, 0, text)
            self.assertEqual(tree.counts()["one/tests"]["ran"], 1)


class IsolationTest(unittest.TestCase):
    def test_each_part_has_its_own_temp(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": TEMP_WRITER})
            tree.suite("two/tests", {"test_b": TEMP_READER})
            code, text = tree.run("--suite", "one/tests", "--suite", "two/tests",
                                  "--jobs", "2")
            self.assertEqual(code, 0, text)

    def test_leftovers_are_ended(self):
        if os.name != "nt":
            self.skipTest("the leftover scan is Windows-only")
        marker = "bvh-leftover-marker"
        proc = subprocess_popen([sys.executable, "-c", "import time; time.sleep(60)",
                                 marker])
        try:
            ended = run_suites.end_leftovers([marker], echo=lambda *a, **k: None)
            self.assertGreaterEqual(len(ended), 1)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()


def subprocess_popen(args):
    import subprocess

    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()
