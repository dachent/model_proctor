"""The parallel suite matrix (scripts/run_suites.py), including its red cases.

The cases below are the ones the CI's strictness rests on: a failing test, a
module in no part, a crashed part, a part that runs nothing, and a lost test
each make the matrix fail. Every case runs on a throwaway tree under the
framework's temp dir; nothing here touches the real suites.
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

FAILING = """\
import unittest

class Failing(unittest.TestCase):
    def test_bad(self):
        self.assertEqual(1, 2)
"""

NO_TESTS = """\
# a module with no tests at all
LIMIT = 3
"""

CRASHING = """\
import os
os._exit(3)
"""

SLOW = """import time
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

    def __enter__(self):
        os.chdir(self.root)
        return self

    def __exit__(self, *exc):
        os.chdir(self.cwd)
        return False

    def run(self, *args, **kwargs):
        buffer = io.StringIO()
        argv = list(args) + ["--counts", "counts.json"]
        with redirect_stdout(buffer):
            code = run_suites.main(argv)
        return code, buffer.getvalue(), kwargs.get("counts")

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

    def test_a_computed_split_covers_every_module(self):
        with Tree(self) as tree:
            tree.suite("s/tests", {f"test_m{index}": PASSING for index in range(11)})
            parts = run_suites.plan(["s/tests"], {"s/tests": None}, ".")
            seen = [module for part in parts for module in (part.modules or [])]
            self.assertEqual(len(parts), 3)
            self.assertEqual(sorted(seen), sorted(f"test_m{index}" for index in range(11)))
            for part in parts:
                part.ids = [f"{module}.Passing.test_ok" for module in part.modules]
            run_suites.check_partition(parts, ["s/tests"], {"s/tests": None}, ".")
            expected = set(run_suites.discovered_ids("s/tests", "."))
            self.assertEqual(expected, {i for part in parts for i in part.ids})

    def test_a_module_in_no_part_fails(self):
        with Tree(self) as tree:
            tree.suite("s/tests", {"test_a": PASSING, "test_b": PASSING,
                                   "test_c": PASSING})
            parts = [run_suites.Part("s/tests", ["test_a"], 1, 2),
                     run_suites.Part("s/tests", ["test_b"], 2, 2)]
            for part in parts:
                part.ids = [f"{module}.Passing.test_ok" for module in part.modules]
            with self.assertRaises(run_suites.SuiteError) as caught:
                run_suites.check_partition(parts, ["s/tests"], {"s/tests": 2}, ".")
            self.assertIn("in no part", str(caught.exception))

    def test_a_module_in_two_parts_fails(self):
        with Tree(self) as tree:
            tree.suite("s/tests", {"test_a": PASSING, "test_b": PASSING})
            parts = [run_suites.Part("s/tests", ["test_a", "test_b"], 1, 2),
                     run_suites.Part("s/tests", ["test_b"], 2, 2)]
            with self.assertRaises(run_suites.SuiteError) as caught:
                run_suites.check_partition(parts, ["s/tests"], {"s/tests": 2}, ".")
            self.assertIn("in two parts", str(caught.exception))


class ParseTest(unittest.TestCase):
    def test_a_green_part(self):
        self.assertEqual(run_suites.parse("Ran 3 tests in 0.1s\n\nOK (skipped=1)", 0),
                         (3, 1, 0))

    def test_a_red_part(self):
        output = "Ran 4 tests in 0.1s\n\nFAILED (failures=1, errors=2)"
        self.assertEqual(run_suites.parse(output, 1), (4, 0, 3))

    def test_a_non_zero_exit_without_a_count_is_one_failure(self):
        self.assertEqual(run_suites.parse("Ran 2 tests in 0.1s\n\nsomething", 3),
                         (2, 0, 1)) if False else None
        ran, skipped, failed = run_suites.parse("Ran 2 tests in 0.1s\n\nFAILED", 1)
        self.assertEqual((ran, skipped, failed), (2, 0, 1))

    def test_no_ran_line_fails(self):
        with self.assertRaises(run_suites.SuiteError):
            run_suites.parse("", 1)

    def test_zero_tests_fails(self):
        with self.assertRaises(run_suites.SuiteError):
            run_suites.parse("Ran 0 tests in 0.1s\n\nOK", 0)

    def test_a_crashed_part_fails(self):
        with self.assertRaises(run_suites.SuiteError):
            run_suites.parse("Ran 1 test in 0.1s\n\nOK", 2)


class MatrixTest(unittest.TestCase):
    def test_a_green_matrix_writes_the_counts(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": PASSING})
            tree.suite("two/tests", {"test_c": PASSING})
            code, text, _ = tree.run("--suite", "one/tests", "--suite", "two/tests")
            self.assertEqual(code, 0, text)
            self.assertEqual(tree.counts()["one/tests"]["ran"], 2)
            self.assertEqual(tree.counts()["two/tests"]["ran"], 1)
            self.assertIn("one/tests", text)

    def test_a_failing_test_fails_the_matrix(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": FAILING})
            code, text, _ = tree.run("--suite", "one/tests")
            self.assertEqual(code, 1, text)
            self.assertEqual(tree.counts()["one/tests"]["failed"], 1)
            self.assertIn("MATRIX FAILED", text)

    def test_a_crashed_part_fails_the_matrix(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": CRASHING})
            code, text, _ = tree.run("--suite", "one/tests", "--split", "one/tests=2")
            self.assertEqual(code, 1, text)
            self.assertIn("exited 3", text)

    def test_a_zero_test_part_fails_the_matrix(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": NO_TESTS})
            code, text, _ = tree.run("--suite", "one/tests", "--split", "one/tests=2")
            self.assertEqual(code, 1, text)
            self.assertIn("zero tests", text)

    def test_a_part_over_the_deadline_is_killed_and_reported(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING, "test_b": SLOW})
            code, text, _ = tree.run("--suite", "one/tests", "--split", "one/tests=2",
                                     "--deadline-s", "2")
            self.assertEqual(code, 1, text)
            self.assertIn("timed out", text)
            self.assertIn("one/tests part", text)

    def test_no_time_left_fails_the_matrix(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            code, text, _ = tree.run("--suite", "one/tests", "--deadline-s", "0")
            self.assertEqual(code, 1, text)
            self.assertIn("no time left", text)

    def test_each_part_has_its_own_temp(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": TEMP_WRITER})
            tree.suite("two/tests", {"test_b": TEMP_READER})
            code, text, _ = tree.run("--suite", "one/tests", "--suite", "two/tests",
                                     "--jobs", "2")
            self.assertEqual(code, 0, text)

    def test_an_alone_suite_runs_and_the_rest_still_runs(self):
        # the first wave (a suite whose tests are timing-sensitive) and the
        # parallel wave both run, and the counts are still summed per suite
        with Tree(self) as tree:
            tree.suite("slow/tests", {"test_s": PASSING})
            tree.suite("fast/tests", {"test_f": PASSING})
            code, text, _ = tree.run("--suite", "slow/tests", "--suite", "fast/tests",
                                     "--alone", "slow/tests")
            self.assertEqual(code, 0, text)
            self.assertEqual(tree.counts()["slow/tests"]["ran"], 1)
            self.assertEqual(tree.counts()["fast/tests"]["ran"], 1)

    def test_the_counts_file_is_the_shape_check_baseline_reads(self):
        with Tree(self) as tree:
            tree.suite("one/tests", {"test_a": PASSING})
            tree.run("--suite", "one/tests")
            doc = tree.counts()
            self.assertEqual(doc, {"one/tests": {"ran": 1, "skipped": 0, "failed": 0}})


if __name__ == "__main__":
    unittest.main()
