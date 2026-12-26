#!/usr/bin/env python3
"""S11f's second class in the per-id table: a host receipt (WIRE/S11f-A).

The plan's S11f row gives every in-scope AT three outcomes — *green in the final
run*, *host receipt* (with its run, the revision it ran on and the later changes
that void it) and *deferred live* (3.8) — and the per-id #121 table the same
shape plus the D-11 drop and the 2026-12-04 supersession. The table accepted the
last four and not a receipt, so four ids whose only honest outcome is a host
record (the S0 baseline record and its per-step rows) stood as gaps.

A receipt is now a disposition like the others and must name what ran, on which
revision, and what voids it: a receipt with none of the three is refused by name,
so the class cannot be used as a place to hide an id.

Run: python -m unittest discover -s core/tests -p "test_traceability_receipt.py" -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
for _path in (_ROOT / "core", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import traceability_report as report  # noqa: E402

RECEIPT = {"ids": "R999", "kind": "receipt", "receipt": "a host run",
           "step": "S0", "revision": "run 1 on rev a",
           "voided_by": ["scripts/count_tests.py"]}


class Receipts(unittest.TestCase):
    def _load(self, rows):
        folder = Path(tempfile.mkdtemp(prefix="s11f-receipt-"))
        path = folder / "dispositions.json"
        path.write_text(json.dumps({"dispositions": rows}), encoding="utf-8")
        self.addCleanup(lambda: None)
        return report.load_dispositions(path)

    def test_a_receipt_is_accepted_and_names_its_run_and_voiding_change(self):
        out = self._load([RECEIPT])
        self.assertEqual(out["R999"]["kind"], "receipt")
        line = report._receipt_detail(out["R999"])
        self.assertIn("a host run", line)
        self.assertIn("S0", line)
        self.assertIn("run 1 on rev a", line)
        self.assertIn("count_tests.py", line)

    def test_a_receipt_without_a_run_revision_or_voiding_change_is_refused(self):
        for missing in ("receipt", "step", "revision", "voided_by"):
            with self.subTest(missing=missing):
                row = dict(RECEIPT)
                row.pop(missing)
                with self.assertRaises(report.ReportRefused) as caught:
                    self._load([row])
                self.assertIn(missing, str(caught.exception.detail))

    def test_the_four_baseline_ids_are_receipts_not_gaps(self):
        path = _ROOT / "docs" / "traceability" / "issue121-dispositions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = {one["ids"]: one for one in data["dispositions"]}
        for one in ("R089", "R102", "AC15", "AC16"):
            self.assertEqual(rows[one]["kind"], "receipt", one)
            for field_name in ("receipt", "step", "revision", "voided_by"):
                self.assertTrue(rows[one].get(field_name), (one, field_name))

    def test_a_receipt_whose_voiding_file_changed_is_void(self):
        row = dict(RECEIPT, revision="abcdef1")
        standing, why = report.receipt_standing(
            row, lambda rev: ["scripts/count_tests.py"])
        self.assertTrue(standing, "a changed voiding file left it standing")
        self.assertIn("count_tests.py", why)
        again, why = report.receipt_standing(
            row, lambda rev: ["some/other/file.py"])
        self.assertFalse(again, "an untouched receipt was called void: %s" % why)
        self.assertEqual(why, "")

    def test_an_unreadable_or_absent_revision_is_never_standing(self):
        row = dict(RECEIPT, revision="not-a-commit")
        for answer in (None, RuntimeError("git refused")):
            def changed(_rev, answer=answer):
                if isinstance(answer, Exception):
                    raise answer
                return answer
            standing, why = report.receipt_standing(row, changed)
            self.assertTrue(standing, "an unreadable revision stood: %s" % why)
            self.assertTrue(why, "the void gives no reason")
        standing, why = report.receipt_standing(row, None)
        self.assertTrue(standing, "with no reading at all it stood")

    def test_the_four_s0_receipts_are_void_on_this_head(self):
        path = _ROOT / "docs" / "traceability" / "issue121-dispositions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = {one["ids"]: one for one in data["dispositions"]}
        for one in ("R089", "R102", "AC15", "AC16"):
            revision = report._first_token(rows[one]["revision"])
            self.assertTrue(revision, (one, rows[one]["revision"]))
            changed = report.changed_since(_ROOT, rows[one]["revision"])
            self.assertIsNotNone(changed, "the revision is not in this repo")
            standing, why = report.receipt_standing(rows[one], lambda rev: changed)
            self.assertTrue(standing,
                            "%s stands although its files changed: %s"
                            % (one, why))

    def test_no_committed_disposition_is_a_gap(self):
        path = _ROOT / "docs" / "traceability" / "issue121-dispositions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        left = [one["ids"] for one in data["dispositions"]
                if one.get("kind") == "gap"]
        self.assertEqual(left, [],
                         "an id still has no outcome: %s" % (left,))


class PartReceipts(unittest.TestCase):
    """S11f's second class at the part: a live run's record, or void.

    The live-only parts of the ATs (S0 and V1's December probes) cannot be held
    by a test. They carry a receipt instead -- the same four fields the per-id
    table takes -- and the report reads each one three ways: standing (shown, and
    counted as a receipt, never as coverage), void because a file it names
    changed, or void because its condition is a setting the report cannot read.
    """

    REV = "aaaaaaa"

    def state(self, receipt, changed=None, changed_since=None):
        part = {"text": "a sentence of the plan, long enough to be quoted",
                "receipt": receipt}
        notes, gaps, receipts = [], [], []
        state = report._part_state(
            part, "CTL-3", 2, _ROOT,
            report._folded(part["text"]), ["S0"], [], notes, gaps,
            report._folded(part["text"]), None, receipts,
            changed_since=changed_since or (lambda rev: list(changed or [])))
        return state, notes, gaps, receipts

    def receipt(self, **over):
        body = {"receipt": "the S0 pinned-check record: PR 136, run 50834863145",
                "step": "S0", "revision": self.REV,
                "voided_by": [".github/workflows/pinned-check.yml"]}
        body.update(over)
        return body

    def test_a_standing_receipt_is_a_receipt_and_never_coverage(self):
        state, notes, gaps, receipts = self.state(self.receipt())
        self.assertEqual(gaps, [])
        self.assertEqual(state, report.RECEIPT)
        self.assertEqual([one["state"] for one in receipts], [report.RECEIPT])
        self.assertTrue(any("shown by a receipt, not a test" in note
                            for note in notes), notes)
        self.assertIn("PR 136", notes[0])

    def test_a_voiding_file_changed_makes_the_part_void_and_names_it(self):
        state, notes, gaps, receipts = self.state(
            self.receipt(), changed=[".github/workflows/pinned-check.yml"])
        self.assertEqual(state, report.VOID)
        self.assertEqual([one["state"] for one in receipts], [report.VOID])
        self.assertTrue(any("VOID now" in note
                            and "pinned-check.yml" in note for note in notes),
                        notes)

    def test_a_setting_the_report_cannot_read_voids_it_by_name(self):
        state, notes, _gaps, receipts = self.state(
            self.receipt(voided_by=["setting:rulesets"]))
        self.assertEqual(state, report.VOID)
        self.assertIn("rulesets", receipts[0]["why"])

    def test_a_part_receipt_missing_a_field_is_a_gap(self):
        for missing in ("receipt", "step", "revision", "voided_by"):
            with self.subTest(missing=missing):
                body = self.receipt()
                body.pop(missing)
                state, _notes, gaps, _receipts = self.state(body)
                self.assertIsNone(state)
                self.assertTrue(any(missing in gap for gap in gaps), gaps)

    def test_a_pending_entry_shown_by_a_receipt_is_not_pending(self):
        entries = {"P0-b": {"step": "S0", "status": "pending",
                            "receipt": self.receipt()}}
        gaps, pending, receipts, notes = [], {}, [], []
        row = report._registry_row("P0-b", entries, _ROOT, ["S0"], gaps,
                                   pending, receipts=receipts, notes=notes,
                                   changed_since=lambda rev: [])
        self.assertEqual(gaps, [])
        self.assertEqual(row.state, report.RECEIPT)
        self.assertEqual(pending, {})
        self.assertEqual(len(receipts), 1)


class CommittedReceipts(unittest.TestCase):
    """The nine live-only parts that the December evidence shows, entered."""

    IDS = ("CTL-3#2", "CTL-3#3", "MRG-1#2", "MRG-5#1", "MRG-5#2", "MRG-5#5",
           "P0-a", "P0-b", "P0-c")

    def registry(self):
        return json.loads(
            (_ROOT / "docs" / "traceability" / "at-registry.json")
            .read_text(encoding="utf-8"))["entries"]

    def test_the_nine_live_parts_carry_a_receipt_and_no_remaining(self):
        entries = self.registry()
        for part_id in self.IDS:
            at_id, _, index = part_id.partition("#")
            entry = entries[at_id]
            if not index:
                self.assertIn("receipt", entry, part_id)
                continue
            part = entry["parts"][int(index) - 1]
            self.assertIn("receipt", part, part_id)
            self.assertNotIn("remaining", part, part_id)
            for field_name in report.receipt_module.REQUIRED:
                self.assertTrue(part["receipt"].get(field_name),
                                (part_id, field_name))

    def test_each_entered_receipt_names_why_it_is_not_standing_today(self):
        entries = self.registry()
        for part_id in self.IDS:
            at_id, _, index = part_id.partition("#")
            row = (entries[at_id]["parts"][int(index) - 1]["receipt"]
                   if index else entries[at_id]["receipt"])
            void, why = report.receipt_standing(
                row, lambda rev: report.changed_since(_ROOT, rev))
            self.assertTrue(why, part_id)
            self.assertEqual(void, True, "%s stands today: %s" % (part_id, why))


if __name__ == "__main__":
    unittest.main()
