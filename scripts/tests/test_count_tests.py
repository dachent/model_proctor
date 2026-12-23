#!/usr/bin/env python3
"""count_tests reads the tree's tests the way the loader does, without running it."""
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import count_tests as counter  # noqa: E402

SUITES = counter.SUITES


def _baseline(counts):
    return {suite: {"ran": counts.get(suite, 0), "skipped": 0, "failed": 0}
            for suite in SUITES}


class Tree:
    """A temporary repository with a baseline and test files, nothing else."""

    def __init__(self, counts=None):
        self._dir = tempfile.TemporaryDirectory(prefix="bvh-count-")
        self.root = Path(self._dir.name)
        (self.root / "docs/baseline").mkdir(parents=True)
        (self.root / "README.md").write_text("a tree\n", encoding="utf-8")
        self.write("docs/baseline/baseline.json",
                   json.dumps(_baseline(counts or {}), indent=2) + "\n")
        self.write("docs/baseline/TEST_BASELINE.md",
                   "# Test baseline\n\n| Suite | Ran | Skipped | Failed |\n"
                   "|---|---|---|---|\n"
                   + "\n".join("| %s | 0 | 0 | 0 |" % suite for suite in SUITES)
                   + "\n| **Total** | 0 | **0** | **0** |\n")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8", newline="\n")
        if name.endswith("__init__.py") or name.endswith(".py"):
            pass
        return path

    def run(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = counter.main(["--root", str(self.root), *args])
        return code, json.loads(out.getvalue())

    def close(self):
        self._dir.cleanup()


class Counted(unittest.TestCase):
    """The number, read from the source."""

    def test_the_script_and_the_loader_agree_on_core_tests(self):
        """Every CI run: the frozen tree's core/tests count, by reader and by loader."""
        loader = unittest.TestLoader()
        start = str(ROOT / "core" / "tests")
        sys.path.insert(0, start)
        try:
            loaded = loader.discover(start, top_level_dir=start).countTestCases()
        finally:
            sys.path.remove(start)
        counted = counter.Suite(ROOT, "core/tests").count()
        self.assertEqual(counted, loaded)

    def test_the_script_never_imports_a_test_file(self):
        tree = Tree()
        self.addCleanup(tree.close)
        marker = tree.root / "marker.txt"
        tree.write("core/tests/__init__.py", "")
        tree.write("core/tests/test_writes.py", f"""
            import pathlib
            import unittest

            pathlib.Path({str(marker)!r}).write_text("imported")

            class Writes(unittest.TestCase):
                def test_one(self):
                    pass
            """)
        code, value = tree.run("--check")
        self.assertEqual(code, 1, value)
        self.assertEqual(value["counts"]["core/tests"]["ran"], 1)
        self.assertFalse(marker.exists(), "the counter imported a test file")

    def test_a_renamed_copy_is_still_only_read(self):
        """The same proof one level down: a helper module that writes on import."""
        tree = Tree()
        self.addCleanup(tree.close)
        marker = tree.root / "helper-imported.txt"
        tree.write("core/tests/test_base.py", f"""
            import pathlib
            import unittest

            pathlib.Path({str(marker)!r}).write_text("imported")


            class Base(unittest.TestCase):
                def test_inherited(self):
                    pass
            """)
        code, value = tree.run("--check")
        self.assertEqual(code, 1)
        self.assertEqual(value["counts"]["core/tests"]["ran"], 1)
        self.assertFalse(marker.exists())

    def test_inheritance_across_files_and_helper_modules(self):
        tree = Tree()
        self.addCleanup(tree.close)
        tree.write("core/tests/doubles.py", """
            import unittest


            class Mixin:
                def test_from_mixin(self):
                    pass
            """)
        tree.write("core/tests/test_one.py", """
            import unittest
            from doubles import Mixin


            class Base(unittest.TestCase):
                def test_inherited(self):
                    pass


            class Concrete(Base, Mixin):
                def test_own(self):
                    pass


            class Overridden(Base):
                def test_inherited(self):
                    pass
            """)
        code, value = tree.run("--check")
        # Base 1 (its own), Concrete 3 (own, inherited, mixin),
        # Overridden 1: the base is a case the loader also runs
        self.assertEqual(value["counts"]["core/tests"]["ran"], 5, value)

    def test_a_removed_method_and_a_removed_class_do_not_count(self):
        tree = Tree()
        self.addCleanup(tree.close)
        tree.write("core/tests/test_gone.py", """
            import unittest


            class Kept(unittest.TestCase):
                def test_one(self):
                    pass

                test_two = None


            class Dropped(unittest.TestCase):
                def test_three(self):
                    pass


            del Dropped
            """)
        code, value = tree.run("--check")
        self.assertEqual(value["counts"]["core/tests"]["ran"], 1, value)

    def test_run_test_counts_once_when_no_test_method_exists(self):
        tree = Tree()
        self.addCleanup(tree.close)
        tree.write("core/tests/test_run.py", """
            import unittest


            class Inner(unittest.TestCase):
                def runTest(self):
                    pass
            """)
        code, value = tree.run("--check")
        self.assertEqual(value["counts"]["core/tests"]["ran"], 1, value)

    def test_load_tests_is_refused_with_its_line(self):
        tree = Tree()
        self.addCleanup(tree.close)
        tree.write("core/tests/test_load.py", """
            import unittest


            def load_tests(loader, tests, pattern):
                return tests
            """)
        code, value = tree.run("--check")
        self.assertEqual(code, 1)
        self.assertEqual(value["code"], "count_undecidable")
        self.assertIn("test_load.py", json.dumps(value))

    def test_an_unknown_base_is_refused_not_guessed(self):
        tree = Tree()
        self.addCleanup(tree.close)
        tree.write("core/tests/test_base.py", """
            import unittest


            class Unknown(Base):
                def test_one(self):
                    pass
            """)
        code, value = tree.run("--check")
        self.assertEqual(code, 1)
        self.assertEqual(value["code"], "count_undecidable")
        self.assertIn("cannot be resolved", json.dumps(value))

    def test_setattr_and_a_test_named_value_are_refused(self):
        tree = Tree()
        self.addCleanup(tree.close)
        tree.write("core/tests/test_setattr.py", """
            import unittest


            class One(unittest.TestCase):
                def test_one(self):
                    pass


            setattr(One, "test_added", lambda self: None)
            """)
        code, value = tree.run("--check")
        self.assertEqual(code, 1)
        self.assertEqual(value["code"], "count_undecidable")
        tree2 = Tree()
        self.addCleanup(tree2.close)
        tree2.write("core/tests/test_value.py", """
            import unittest


            class Two(unittest.TestCase):
                test_data = 5
            """)
        code, value = tree2.run("--check")
        self.assertEqual(code, 1)
        self.assertEqual(value["code"], "count_undecidable")


class Written(unittest.TestCase):
    """--check, --write and the floor."""

    def test_write_then_check_agrees_and_keeps_skips(self):
        tree = Tree()
        self.addCleanup(tree.close)
        tree.write("core/tests/test_three.py", """
            import unittest


            class Three(unittest.TestCase):
                def test_a(self):
                    pass

                def test_b(self):
                    pass

                def test_c(self):
                    pass
            """)
        baseline = json.loads((tree.root / "docs/baseline/baseline.json")
                              .read_text(encoding="utf-8"))
        baseline["core/tests"]["skipped"] = 2
        (tree.root / "docs/baseline/baseline.json").write_text(
            json.dumps(baseline), encoding="utf-8")
        code, value = tree.run("--write")
        self.assertEqual(code, 0, value)
        written = json.loads((tree.root / "docs/baseline/baseline.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(written["core/tests"]["ran"], 3)
        self.assertEqual(written["core/tests"]["skipped"], 2)
        table = (tree.root / "docs/baseline/TEST_BASELINE.md").read_text(
            encoding="utf-8")
        self.assertIn("| core/tests | 3 | 2 | 0 |", table)
        self.assertIn("| **Total** | 3 | **2** | **0** |", table)
        code, value = tree.run("--check")
        self.assertEqual(code, 0, value)

    def test_a_lower_count_is_written_only_with_a_reason(self):
        tree = Tree({"core/tests": 5})
        self.addCleanup(tree.close)
        tree.write("core/tests/test_one.py", """
            import unittest


            class One(unittest.TestCase):
                def test_one(self):
                    pass
            """)
        code, value = tree.run("--write")
        self.assertEqual(code, 1)
        self.assertEqual(value["code"], "count_lower_refused")
        code, value = tree.run("--write", "--allow-lower", "a merge dropped four")
        self.assertEqual(code, 0, value)
        self.assertEqual(value["lowered"], ["core/tests"])
        written = json.loads((tree.root / "docs/baseline/baseline.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(written["core/tests"]["ran"], 1)

    def test_an_unchanged_file_is_not_rewritten_by_check(self):
        tree = Tree({"core/tests": 0})
        self.addCleanup(tree.close)
        before = (tree.root / "docs/baseline/baseline.json").read_text(
            encoding="utf-8")
        code, value = tree.run("--check")
        self.assertEqual(code, 0, value)
        after = (tree.root / "docs/baseline/baseline.json").read_text(
            encoding="utf-8")
        self.assertEqual(before, after)


class RefusalIsACode(unittest.TestCase):
    """The count is a control: it exits non-zero and says why."""

    def test_the_script_is_a_check_command(self):
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/count_tests.py"),
             "--check", "--root", str(ROOT)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        value = json.loads(run.stdout)
        self.assertTrue(value["ok"])
        stored = json.loads((ROOT / "docs/baseline/baseline.json").read_text(
            encoding="utf-8"))
        for suite in SUITES:
            self.assertEqual(value["counts"][suite]["ran"],
                             stored[suite]["ran"], suite)


if __name__ == "__main__":
    unittest.main()
