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
import test_bar_b as tick_fixture  # noqa: E402
#: `Admission`'s own base is the bare name `Base`, and count_tests resolves an
#: ancestor's base in the module of the class it reads; bind it here.
from test_bar_b import Base  # noqa: E402,F401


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


class WaiverAtTheTick(tick_fixture.Admission):
    """The governor's own decision (`gov/bar_hook.py`), with a stored waiver.

    The hook hands `admission.check` a `Judged` record and no waivers; a waiver
    row that stands in the store for another sprint's verdict must not make the
    hook approve an admission that has no verdict of its own.
    """

    def stored_waiver(self):
        import json
        for run, arm in (("A-9", "A"), ("A-8", "A"), ("B-9", "B")):
            self.bed.conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, status) VALUES(?,?,?,?,?,?,?)",
                (run, arm, "s9", 1 if run != "A-8" else 2,
                 "tree-main" if arm == "A" else "tree-other", "m" * 64,
                 "complete"))
        self.bed.conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "compared_paths, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("V-9", "s9", "A-9", "A-8", "B-9", "tree-main", "tree-other", 1,
             "PASS", 1, json.dumps([]), "2026-12-20T10:00:00Z"))
        self.bed.conn.execute(
            "INSERT INTO waivers(id, verdict_id, item, owner_source_id, text, "
            "created_at) VALUES(?,?,?,?,?,?)",
            ("W-9", "V-9", "a comparison", "jira:comment:900",
             "the owner waived one item of another sprint", "2026-12-20T10:00:00Z"))
        self.bed.conn.commit()

    def test_a_waiver_standing_elsewhere_does_not_approve_the_admission(self):
        host = self.host(verdict=None)
        self.stored_waiver()
        one = self.answer(self.tick_main(host))
        self.assertFalse(one["approved"], one)
        self.assertIn("verdict_missing", one["codes"], one)
        self.assertEqual(host.writes, [],
                         "a stored waiver was taken for the run")


if __name__ == "__main__":
    unittest.main()
