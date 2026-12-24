#!/usr/bin/env python3
"""The fake adapters are test code: no product module may reach them (TRK-2).

Plan TRK-2 asks for "a test-only fake (not importable from the product)". A path
rule is not an import rule, so the check is static: every product module in the
tree is parsed, and an import of `fakes`, `fake_tracker` or `fake_code_host` —
from inside `core/tests/fakes/` or by a path that reaches it — is a failure.

The walk is fed a synthetic importer and a synthetic non-importer first, so a
walker that had stopped seeing these imports could not pass by seeing nothing.

Run: python -m unittest discover -s core/tests -v
"""
import ast
import sys
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FAKES = ("fakes", "fake_tracker", "fake_code_host")
# The directories that hold shipped code. `core/tests` holds the fakes and their
# callers, so it is not a product tree.
PRODUCT = ("core", "packages", "harnesses", "scripts", "evals")


def product_files():
    for folder in PRODUCT:
        for path in sorted((ROOT / folder).rglob("*.py")):
            if "tests" in path.parts[len(ROOT.parts):]:
                continue
            if "tests" in path.relative_to(ROOT).parts:
                continue
            yield path


def imported_names(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            names.add(module.split(".")[0])
            for alias in node.names:
                names.add(alias.name)
    return names


def reaches_a_fake(tree):
    return sorted(name for name in imported_names(tree)
                  if name in FAKES or name.startswith("fakes."))


class Walker(unittest.TestCase):
    def test_the_walker_sees_a_fake_import(self):
        tree = ast.parse("import fake_tracker\n")
        self.assertEqual(reaches_a_fake(tree), ["fake_tracker"])
        tree = ast.parse("from fakes.fake_tracker import FakeTracker\n")
        self.assertIn("fakes.fake_tracker", reaches_a_fake(tree))
        tree = ast.parse("import interfaces\n")
        self.assertEqual(reaches_a_fake(tree), [])

    def test_no_product_module_reaches_a_fake(self):
        offenders = []
        for path in product_files():
            # a file's own deprecated escape sequences are not this walk's
            # finding (`harnesses/kimi-code/runner/runner.py` has one today);
            # the imports are, and they parse either way
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"))
                except SyntaxError as exc:
                    self.fail(f"{path.relative_to(ROOT)} does not parse: {exc}")
            found = reaches_a_fake(tree)
            if found:
                offenders.append(f"{path.relative_to(ROOT)}: {found}")
        self.assertEqual(offenders, [],
                         "a product module imports the test-only fakes")

    def test_the_product_trees_are_the_ones_scanned(self):
        scanned = [path.relative_to(ROOT).as_posix() for path in product_files()]
        self.assertIn("core/interfaces.py", scanned)
        self.assertIn("core/conformance.py", scanned)
        self.assertNotIn("core/tests/fakes/fake_tracker.py", scanned)
        self.assertGreater(len(scanned), 40,
                           "a walk of the product found almost nothing")

    def test_the_fakes_live_under_the_test_tree_and_nowhere_else(self):
        for name in ("fake_tracker.py", "fake_code_host.py"):
            places = [path.relative_to(ROOT).as_posix()
                      for path in ROOT.rglob(name)
                      if ".git" not in path.parts]
            self.assertEqual(places, [f"core/tests/fakes/{name}"],
                             f"{name} is not only in core/tests/fakes")


if __name__ == "__main__":
    unittest.main()
