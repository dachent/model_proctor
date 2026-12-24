#!/usr/bin/env python3
"""Every refusal code and every verdict reason the A/B tool can produce is named.

The codes are what `AbRefused` carries and the command answers with exit 2; the
reasons are what a verdict says about itself. Each list is compared with the
source and with `docs/steps/S11-inc-B.md`, both ways, so a new one cannot be added
without being documented and a stale one cannot linger. The verdict vocabulary
is also checked against `core/state_schema.py`, which this tool copies for speed
(it is started once per collect and once per compare).
"""
import re
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))

import sprint_ab  # noqa: E402
import state_schema  # noqa: E402

MODULES = ("sprint_ab.py", "ab_git.py", "ab_store.py", "ab_cli.py")
DOC = _ROOT / "docs" / "steps" / "S11-inc-B.md"


def _text(name):
    return (_ROOT / "core" / name).read_text(encoding="utf-8")


def raised_codes():
    codes = set()
    for name in MODULES:
        codes |= set(re.findall(r'AbRefused\(\s*"([a-z_]+)"', _text(name)))
    return codes


def verdict_reasons():
    reasons = set()
    for name in MODULES:
        text = _text(name)
        reasons |= set(re.findall(
            r'_stop\(\s*result\s*,\s*[A-Z_]+\s*,\s*"([a-z_]+)"', text))
        reasons |= set(re.findall(
            r'return \(\s*[A-Z_]+\s*,\s*"([a-z_]+)"', text))
    return reasons


def _between(start, end):
    text = DOC.read_text(encoding="utf-8")
    body = text[text.index(start):]
    return body[:body.index(end)]


def documented_codes():
    return set(re.findall(r"`([a-z_]+)`", _between("Refusal codes, each answered",
                                                  "Verdict reasons, in the result")))


def documented_reasons():
    return set(re.findall(r"`([a-z_]+)`", _between("Verdict reasons, in the result",
                                                  "`core/tests/test_ab_codes.py`")))


class Codes(unittest.TestCase):
    def test_every_code_raised_is_documented(self):
        self.assertEqual(sorted(raised_codes() - documented_codes()), [])

    def test_no_documented_code_is_stale(self):
        self.assertEqual(sorted(documented_codes() - raised_codes()), [])

    def test_every_reason_is_documented(self):
        self.assertEqual(sorted(verdict_reasons() - documented_reasons()), [])

    def test_no_documented_reason_is_stale(self):
        self.assertEqual(sorted(documented_reasons() - verdict_reasons()), [])


class Vocabulary(unittest.TestCase):
    """The constants this tool copies from the frozen schema still agree with it."""

    def test_the_verdicts_are_the_schema_s(self):
        self.assertEqual((sprint_ab.PASS, sprint_ab.FAIL, sprint_ab.NOT_MEASURED,
                          sprint_ab.NO_OUTPUT_CHANGE, sprint_ab.INCOMPLETE),
                         state_schema.VERDICTS)

    def test_the_item_results_are_the_schema_s(self):
        self.assertEqual(sprint_ab.ITEM_RESULTS, state_schema.AB_ITEM_RESULTS)

    def test_the_reasons_are_not_verdicts(self):
        self.assertEqual(sorted(verdict_reasons() & set(state_schema.VERDICTS)), [])


if __name__ == "__main__":
    unittest.main()
