#!/usr/bin/env python3
"""Every refusal code and every verdict reason the A/B tool can produce is named.

The codes are what `AbRefused` carries and the command answers with exit 2; the
reasons are what a verdict says about itself. Each list is compared with the source
both ways, so a new one cannot be added without being documented and a stale one
cannot linger.
"""
import re
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))

CODES = (
    "ab_run_differs", "alias_run_missing", "attempt_data_missing",
    "baseline_invalid", "baseline_missing", "declaration_invalid",
    "derived_invalid", "empty_range", "git_failed", "host_invalid",
    "json_invalid", "manifest_invalid", "manifest_missing", "run_differs",
    "run_elsewhere", "run_incomplete", "run_invalid", "run_manifest_differs",
    "spec_invalid", "sprint_missing", "test_file_missing", "verdict_differs",
    "verdict_invalid", "waiver_invalid",
)

REASONS = (
    "attempts_exhausted", "b_failed", "candidate_not_complete",
    "candidate_not_first", "declared_change_missing", "declared_changes_present",
    "invalid_waiver", "no_output_change_or_none_declared", "noise_floor",
    "planted_not_tried", "record_disagrees", "repeat_elsewhere", "run_incomplete",
    "runner_lost", "same_tree_flip", "undeclared_change",
)


def _text(name):
    return (_ROOT / "core" / name).read_text(encoding="utf-8")


def raised_codes():
    codes = set()
    for name in ("sprint_ab.py", "ab_git.py", "ab_store.py"):
        codes |= set(re.findall(r'AbRefused\(\s*"([a-z_]+)"', _text(name)))
    return codes


def verdict_reasons():
    reasons = set()
    for name in ("sprint_ab.py", "ab_store.py"):
        reasons |= set(re.findall(r'result\.reason = "([a-z_]+)"', _text(name)))
    return reasons


class Codes(unittest.TestCase):
    def test_every_code_raised_is_documented(self):
        self.assertEqual(sorted(raised_codes() - set(CODES)), [])

    def test_no_documented_code_is_stale(self):
        self.assertEqual(sorted(set(CODES) - raised_codes()), [])

    def test_every_reason_is_documented(self):
        self.assertEqual(sorted(verdict_reasons() - set(REASONS)), [])

    def test_no_documented_reason_is_stale(self):
        self.assertEqual(sorted(set(REASONS) - verdict_reasons()), [])


if __name__ == "__main__":
    unittest.main()
