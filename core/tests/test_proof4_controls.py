#!/usr/bin/env python3
"""CTL-1#6: a module only the tests import is refused as unwired (P7-41).

The shipped guard is the shipped-callers walk (`core/tests/test_shipped_callers.py`),
which CI runs. The clause is P7-41's shape: a module in the product tree that
nothing on the production path reaches -- a test that imports it is not a caller
-- is unwired, and the walk names it. The walk's other refusal is a module that
is reached but whose every call throws its answer away; the one exception there
is a registry control that declares the module's delta.

This node plants both shapes in a temporary tree, with no repository state of
its own: one shipped entry point, one module a **test file** imports, and one
module the entry point calls while dropping the answer.

Run: python -m unittest discover -s core/tests -p "test_proof4_controls.py" -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import test_shipped_callers as callers  # noqa: E402

ENTRY = "core/reached.py"
COMPARATOR = "core/comparator.py"
DROPPED = "core/sorter.py"
TEST_ONLY_CALLER = "core/tests/test_compare.py"


def _tree(root, entry="VALUE = 1\n"):
    """One temporary product tree: an entry point and a module a test loads."""
    for folder in callers.SHIPPED:
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / ENTRY).write_text(entry, encoding="utf-8", newline="")
    (root / COMPARATOR).write_text("VALUE = 2\n", encoding="utf-8", newline="")
    (root / "core" / "tests").mkdir(parents=True, exist_ok=True)
    (root / TEST_ONLY_CALLER).write_text(
        "import unittest\n\nimport comparator\n\n\n"
        "class Compare(unittest.TestCase):\n"
        "    def test_the_comparator_answers(self):\n"
        "        self.assertEqual(comparator.VALUE, 2)\n",
        encoding="utf-8", newline="")


def _dropping_entry():
    """The entry point imports a shipped module and calls it for nothing."""
    return ("import sorter\n\n\ndef main():\n    sorter.sort_now()\n"
            "    return 0\n\n\nif __name__ == '__main__':\n    main()\n")


def _delta(root, module):
    folder = root / "docs" / "controls" / "registry"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "declared.json").write_text(json.dumps({
        "schema": "bvh.controls.registry/1", "module": ENTRY,
        "controls": [{"id": "ctl-p4-declared", "requirement": "CTL-1",
                      "owner_step": "S4", "module": ENTRY, "state": "live",
                      "delta": {"module": module, "reason": "the test reads it",
                                "text": "the sorter's answer is read"}}]}),
        encoding="utf-8", newline="")


class TestOnlyModule(unittest.TestCase):
    """A module the tests import has no shipped caller: unwired, by name."""

    def test_a_module_only_a_test_imports_is_refused_as_unwired(self):
        with tempfile.TemporaryDirectory(prefix="p4-ctl1-") as scratch:
            root = Path(scratch)
            _tree(root)
            left = callers.walk(root, entry_points=[ENTRY], named=())
            self.assertEqual(left, [COMPARATOR],
                             "a module no shipped file reaches must be refused, "
                             "whatever a test imports; the walk found %r" % (left,))
            self.assertNotIn(ENTRY, left, "the entry point is reached")

    def test_a_testible_module_the_entry_point_calls_is_reached(self):
        with tempfile.TemporaryDirectory(prefix="p4-ctl1-") as scratch:
            root = Path(scratch)
            _tree(root, entry=_dropping_entry())
            (root / DROPPED).write_text(
                "def sort_now():\n    return 1\n", encoding="utf-8", newline="")
            left = callers.walk(root, entry_points=[ENTRY], named=())
            self.assertNotIn(DROPPED, left,
                             "a module the entry point calls is reached, however "
                             "its answer is used: %r" % (left,))


class DroppedAnswer(unittest.TestCase):
    """The walk's second refusal, and its one exception: a declared delta."""

    def test_a_reached_module_with_its_answer_dropped_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="p4-ctl1-") as scratch:
            root = Path(scratch)
            _tree(root, entry=_dropping_entry())
            (root / DROPPED).write_text(
                "def sort_now():\n    return 1\n", encoding="utf-8", newline="")
            self.assertEqual(callers.result_unused(root, entry_points=[ENTRY],
                                                   named=()),
                             [DROPPED],
                             "every call's value is dropped, so the module is "
                             "not reached for anything")
            self.assertIn(DROPPED, callers.refused(root, entry_points=[ENTRY],
                                                   named=()),
                          "no registry control declares the module's delta, so "
                          "the walk refuses it")

    def test_a_declared_delta_is_the_one_exception(self):
        with tempfile.TemporaryDirectory(prefix="p4-ctl1-") as scratch:
            root = Path(scratch)
            _tree(root, entry=_dropping_entry())
            (root / DROPPED).write_text(
                "def sort_now():\n    return 1\n", encoding="utf-8", newline="")
            _delta(root, DROPPED)
            self.assertEqual(callers.refused(root, entry_points=[ENTRY],
                                             named=()),
                             [], "a delta names the module's change, so it is "
                                 "not refused as unwired")
            self.assertEqual(callers.delta_problems(root, entry_points=[ENTRY],
                                                    named=()),
                             [], "the declared delta is well formed and names a "
                                 "module whose answer is dropped")


if __name__ == "__main__":
    unittest.main()
