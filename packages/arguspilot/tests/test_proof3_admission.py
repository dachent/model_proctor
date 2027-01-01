#!/usr/bin/env python3
"""MRG-5#3: a waiver never stands in for the sprint's A/B run.

The clause (plan line 160, R14): an admission PR without a sprint A/B verdict
"gets no governor check"; a waiver covers an item of a verdict, never its
absence. The reader's objection was that the pinned nodes caught a missing and a
failed verdict, but an admission whose only support was a waiver stayed
approved.

The node calls the shipped decision the governor's bar hook calls
(`gov/bar_hook.py` -> `bar/admission.check`) on a real read of an admission PR,
with one waiver and no verdict: the admission must not be approved, and the
refusal must name the missing verdict.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_admission.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "bar"), str(_REPO / "core")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import admission  # noqa: E402
import test_bar_approval as fixture  # noqa: E402


class WaiverOnly(unittest.TestCase):
    def test_a_waiver_alone_gets_the_admission_no_check(self):
        bed = fixture.Bed(self)
        read = bed.read()
        one = admission.check(read, None,
                             waivers={"item-1": "owner:comment:1"})
        self.assertFalse(one.approved, one.as_dict())
        self.assertIn("verdict_missing", one.codes, one.as_dict())
        self.assertEqual(one.verdict, "", one.as_dict())

    def test_many_waivers_are_still_not_a_verdict(self):
        bed = fixture.Bed(self)
        read = bed.read()
        one = admission.check(
            read, None,
            waivers={"item-%d" % number: "owner:comment:%d" % number
                     for number in range(1, 6)})
        self.assertFalse(one.approved, one.as_dict())
        self.assertIn("verdict_missing", one.codes, one.as_dict())

if __name__ == "__main__":
    unittest.main()
