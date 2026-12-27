#!/usr/bin/env python3
"""Every test name the step plan cites exists (plan 4.3 S11-inc).

A step plan that names a test nobody wrote is a claim without a carrier: the
round-2 review found seven. This suite reads `docs/steps/S11-inc.md`, takes every
`test_…` name in it and requires it as a `def` in one of the repository's test
files. A name in prose that is not a test (a module that holds tests) is allowed
only when the file it names exists.
"""
import re
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
DOC = _ROOT / "docs" / "steps" / "S11-inc.md"
SUITES = ("core/tests", "scripts/tests", "packages/arguspilot/tests",
          "harnesses/kimi-code/delegate/tests", "harnesses/kimi-code/runner/tests",
          "harnesses/kimi-code/replay/tests", "harnesses/kimi-code/wirewatch/tests",
          "harnesses/kimi-code/loop/tests", "evals/tests")
NAME = re.compile(r"\btest_[A-Za-z0-9_]+\b")
PATH = re.compile(r"`?((?:core|scripts|packages|harnesses|evals)/[A-Za-z0-9_/]+\.py)")


def _modules():
    """The stems of the test files: `test_sprint_ab.Class.test_x` names one."""
    return {path.stem for suite in SUITES for path in (_ROOT / suite).rglob("*.py")}


def _definitions():
    names = set()
    for suite in SUITES:
        root = _ROOT / suite
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            names |= set(re.findall(r"^(?:\s*)(?:async )?def (test_[A-Za-z0-9_]+)",
                                    text, re.M))
    return names


class DocNames(unittest.TestCase):
    def test_the_step_plan_exists(self):
        self.assertTrue(DOC.is_file(), DOC)

    def test_every_test_name_it_cites_exists(self):
        text = DOC.read_text(encoding="utf-8")
        defined = _definitions()
        cited = sorted(set(NAME.findall(text)))
        self.assertTrue(cited, "the step plan names no test at all")
        modules = _modules()
        missing = [name for name in cited
                   if name not in defined and name not in modules]
        self.assertEqual(missing, [], "cited but not defined: %s" % missing)

    def test_every_test_file_it_cites_exists(self):
        text = DOC.read_text(encoding="utf-8")
        missing = [path for path in sorted(set(PATH.findall(text)))
                   if not (_ROOT / path).is_file()]
        self.assertEqual(missing, [], "cited but absent: %s" % missing)


if __name__ == "__main__":
    unittest.main()
