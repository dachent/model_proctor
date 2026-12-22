#!/usr/bin/env python3
"""The traceability report (plan 4.3 S11-inc R7/R11; plan 5 and 5.1).

Two kinds of test here. The rules are exercised on small synthetic plan and
contract documents, so the suite holds no design text. The data files this repo
commits -- the AT registry, the #121 dispositions and the id index -- are held to
each other and to the repository's own tests, which is the half CI can check
without the plan and the contract; their join to those two documents is the
recorded run of `core/traceability_report.py` in the lane report.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))

import traceability_report as tr  # noqa: E402

PLAN = """# Plan

### 1.1 Top 12 (owner-raised first)
1. **#2 Tickets closed Done on merge.** *Raised by owner.* S3. Lost ~56 h.
2. **#14 Checks that pass by construction.** S3. Lost ~10 h.

### 1.2 Remaining in-scope lessons (rank order)
| # | Lesson | Sev |
|---|---|---|
| 9 | Green declared before a terminal result | S3 |
| 10 | Flaky gates retried to green | S3 |

### 1.3 Sprawl register
Nothing here.

### 1.4 Out of scope: one project's metrics
| #32 Metric definitions not fixed | Content of the source project | removed |

## 2. Requirements by component

### 5.0 nothing

## 5. Traceability (lesson -> requirement -> step -> acceptance test)
| # | Req | Step | AT |
|---|---|---|---|
| 2 | CLO-1, P0-c | S-IMP, S6 | close-at-own-merge refused |
| 9 | CLO-5 | S6 | healed without a re-run refused |
| 10 | CTL-5 | S4 | same-tree flip quarantined |
| 14 | CTL-1 | S4 | broken seed not live |
| R9 | STO-1 | S1a | probe recorded |

### 5.1 Baseline traceability
| Source | Req | Step | AT |
|---|---|---|---|
| Sprint 2026-12 (R23) | COU-2 | S8 | cap replay |
| Owner 2026-12-05 | SES-1 | S3, S7a | contract test |

### 5.2 Scripted trace check
Nothing here.
"""

CONTRACT = """# Contract

| ID | Lines | Heading | Requirement | Type | Stated acceptance test |
|---|---|---|---|---|---|
| R001 | 5 | Intro | one controller | K | none |
| R002 | 62 | 01 / plan | tracker owns the plan | K | none |
| R003 | 68 | 01 / owner | the ledger durably owns state | C | none |

| AC | Lines | Criterion |
|---|---|---|
| AC01 | 103 | existing plan consumed |
| AC02 | 105 | missing plan published |
"""

REGISTRY = {"entries": {
    "CLO-1": {"step": "S6", "status": "built",
              "tests": ["core/tests/test_state_schema.py::VersionTest"]},
    "P0-c": {"step": "S0", "status": "pending"},
    "CLO-5": {"step": "S6", "status": "pending"},
    "CTL-5": {"step": "S4", "status": "pending"},
    "CTL-1": {"step": "S4", "status": "pending"},
    "STO-1": {"step": "S1a", "status": "built",
              "tests": ["core/tests/test_paths.py"]},
    "COU-2": {"step": "S8", "status": "pending"},
    "SES-1": {"step": "S7a", "status": "pending"},
}}

DISPOSITIONS = {"dispositions": [
    {"ids": "R001-R003", "kind": "at", "at": "CFG-1 (S-PLN)", "about": "x"},
    {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2 (S-PLN)", "about": "y"},
]}


class _Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-trace-"))
        self.plan = self.write("plan.md", PLAN)
        self.contract = self.write("contract.md", CONTRACT)
        self.registry = self.json("registry.json", REGISTRY)
        self.dispositions = self.json("dispositions.json", DISPOSITIONS)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def json(self, name, data):
        return self.write(name, json.dumps(data))

    def report(self, **overrides):
        kwargs = dict(plan=self.plan, contract=self.contract,
                      registry=self.registry, dispositions=self.dispositions,
                      root=_ROOT)
        kwargs.update(overrides)
        return tr.check(**kwargs)


class Lessons(_Temp):
    def test_every_in_scope_lesson_carries_its_at_id(self):
        report = self.report()
        self.assertTrue(report.ok, report.summary())
        by_key = {row.key: row for row in report.lessons}
        self.assertEqual(sorted(by_key, key=int), ["2", "9", "10", "14"])
        self.assertEqual(by_key["2"].at_ids, ["CLO-1", "P0-c"])
        self.assertEqual(by_key["9"].at_ids, ["CLO-5"])
        self.assertEqual(by_key["9"].step, "S6")

    def test_a_lesson_absent_from_section_5_is_reported(self):
        plan = self.write("plan-gap.md", PLAN.replace(
            "| 10 | CTL-5 | S4 | same-tree flip quarantined |\n", ""))
        report = self.report(plan=plan)
        self.assertFalse(report.ok)
        self.assertTrue(any("lesson #10" in gap for gap in report.gaps),
                        report.gaps)
        self.assertIn("NO AT", [row.status for row in report.lessons
                                if row.key == "10"])

    def test_an_out_of_scope_lesson_is_not_required(self):
        report = self.report()
        self.assertFalse(any("#32" in gap for gap in report.gaps), report.gaps)
        self.assertNotIn("32", [row.key for row in report.lessons])

    def test_a_section_5_row_for_no_lesson_is_reported(self):
        plan = self.write("plan-extra.md", PLAN.replace(
            "### 5.1 Baseline traceability",
            "| 77 | OPS-1 | S9 | one action |\n\n### 5.1 Baseline traceability"))
        report = self.report(plan=plan)
        self.assertFalse(report.ok)
        self.assertTrue(any("row #77" in gap for gap in report.gaps), report.gaps)

    def test_a_row_with_no_at_id_is_reported(self):
        plan = self.write("plan-empty.md", PLAN.replace(
            "| 10 | CTL-5 | S4 | same-tree flip quarantined |",
            "| 10 |  | S4 | nothing |"))
        report = self.report(plan=plan)
        self.assertTrue(any("lesson #10 names no AT id" in gap
                            for gap in report.gaps), report.gaps)


class FiveOne(_Temp):
    def test_every_row_is_listed_with_its_at(self):
        report = self.report()
        self.assertEqual(len(report.five_one), 2)
        first = report.five_one[0]
        self.assertIn("Sprint 2026-12", first.key)
        self.assertEqual(first.at_ids, ["COU-2"])
        self.assertEqual(first.step, "S8")
        self.assertEqual(report.five_one[1].at_ids, ["SES-1"])


class Registry(_Temp):
    def test_an_at_with_no_registry_entry_fails_the_report(self):
        registry = self.json("registry-gap.json", {"entries": {
            key: value for key, value in REGISTRY["entries"].items()
            if key != "CLO-5"}})
        report = self.report(registry=registry)
        self.assertFalse(report.ok)
        self.assertTrue(any("CLO-5 has no entry" in gap for gap in report.gaps),
                        report.gaps)

    def test_a_registry_test_the_repo_does_not_hold_is_reported(self):
        entries = dict(REGISTRY["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "built",
                            "tests": ["core/tests/test_not_here.py"]}
        report = self.report(registry=self.json("r2.json", {"entries": entries}))
        self.assertFalse(report.ok)
        self.assertTrue(any("test_not_here.py: no such file" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_registry_test_name_the_file_does_not_hold_is_reported(self):
        entries = dict(REGISTRY["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "built",
                            "tests": ["core/tests/test_paths.py::NoSuchClass"]}
        report = self.report(registry=self.json("r3.json", {"entries": entries}))
        self.assertTrue(any("NoSuchClass" in gap for gap in report.gaps),
                        report.gaps)

    def test_a_pending_entry_without_a_step_is_reported(self):
        entries = dict(REGISTRY["entries"])
        entries["CLO-5"] = {"status": "pending"}
        report = self.report(registry=self.json("r4.json", {"entries": entries}))
        self.assertTrue(any("CLO-5 is pending but names no step" in gap
                            for gap in report.gaps), report.gaps)

    def test_an_alias_points_at_an_entry_the_registry_holds(self):
        entries = dict(REGISTRY["entries"])
        entries["STO-9"] = {"status": "alias", "of": "STO-1"}
        plan = self.write("plan-alias.md", PLAN.replace(
            "| 14 | CTL-1 | S4 | broken seed not live |",
            "| 14 | STO-9 | S1a | old name |"))
        report = self.report(registry=self.json("r5.json", {"entries": entries}),
                             plan=plan)
        self.assertTrue(report.ok, report.summary())
        entries["STO-9"] = {"status": "alias", "of": "NOPE-1"}
        report = self.report(registry=self.json("r6.json", {"entries": entries}),
                             plan=plan)
        self.assertTrue(any("alias of 'NOPE-1'" in gap for gap in report.gaps),
                        report.gaps)


class Issue121(_Temp):
    def test_every_id_has_exactly_one_disposition(self):
        report = self.report()
        self.assertEqual([row.key for row in report.issue121],
                         ["R001", "R002", "R003", "AC01", "AC02"])
        self.assertTrue(all(row.status == "at" for row in report.issue121))

    def test_an_id_with_no_disposition_is_reported_and_fails(self):
        dispositions = self.json("d-gap.json", {"dispositions": [
            {"ids": "R001-R002", "kind": "at", "at": "CFG-1", "about": "x"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2", "about": "y"}]})
        report = self.report(dispositions=dispositions)
        self.assertFalse(report.ok)
        self.assertTrue(any("R003 has no disposition" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_disposition_for_an_unknown_id_is_refused(self):
        dispositions = self.json("d-unknown.json", {"dispositions": [
            {"ids": "R001-R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"},
            {"ids": "R999", "kind": "at", "at": "CFG-1"}]})
        with self.assertRaises(tr.ReportRefused) as ctx:
            self.report(dispositions=dispositions)
        self.assertEqual(ctx.exception.code, "disposition_unknown_id")

    def test_a_duplicate_disposition_is_refused(self):
        dispositions = self.json("d-dup.json", {"dispositions": [
            {"ids": "R001", "kind": "at", "at": "CFG-1"},
            {"ids": "R001-R002", "kind": "at", "at": "CFG-1"},
            {"ids": "R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        with self.assertRaises(tr.ReportRefused) as ctx:
            self.report(dispositions=dispositions)
        self.assertEqual(ctx.exception.code, "disposition_duplicate")

    def test_a_deferral_or_a_drop_carries_its_source(self):
        dispositions = self.json("d-kind.json", {"dispositions": [
            {"ids": "R001", "kind": "deferral", "deferral": "3.8: row", "trigger": "t"},
            {"ids": "R002", "kind": "drop", "drop": "D-11"},
            {"ids": "R003", "kind": "superseded", "superseded": "2026-12-04"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertTrue(report.ok, report.summary())
        statuses = {row.key: row.status for row in report.issue121}
        self.assertEqual(statuses["R001"], "deferral")
        self.assertEqual(statuses["R002"], "drop")
        self.assertEqual(statuses["R003"], "superseded")

    def test_an_at_disposition_without_an_at_is_a_gap(self):
        dispositions = self.json("d-noat.json", {"dispositions": [
            {"ids": "R001-R003", "kind": "at", "about": "x"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertTrue(any("R001 is an AT disposition with no AT id" in gap
                            for gap in report.gaps), report.gaps)


class Inputs(_Temp):
    def test_a_missing_plan_or_contract_refuses(self):
        for kwargs, code in (({"plan": self.tmp / "absent.md"}, "plan_missing"),
                             ({"contract": self.tmp / "absent.md"},
                              "contract_missing")):
            with self.assertRaises(tr.ReportRefused) as ctx:
                self.report(**kwargs)
            self.assertEqual(ctx.exception.code, code)

    def test_a_plan_with_no_lesson_refuses(self):
        plan = self.write("plan-empty.md", "# Plan\n\n### 1.1 Top\n\n### 1.2 Rest\n")
        with self.assertRaises(tr.ReportRefused) as ctx:
            self.report(plan=plan)
        self.assertEqual(ctx.exception.code, "plan_unreadable")

    def test_a_disposition_file_of_the_wrong_shape_refuses(self):
        with self.assertRaises(tr.ReportRefused) as ctx:
            self.report(dispositions=self.json("d-bad.json", {"rows": []}))
        self.assertEqual(ctx.exception.code, "dispositions_invalid")


class CommittedData(unittest.TestCase):
    """The data this repo commits: held to each other and to the repo's tests."""

    def test_dispositions_cover_the_id_index_exactly_once(self):
        index = json.loads((_ROOT / "docs/traceability/issue121-ids.json")
                           .read_text(encoding="utf-8"))
        rows = tr.load_dispositions(
            _ROOT / "docs/traceability/issue121-dispositions.json")
        expected = set(index["req"]) | set(index["ac"])
        self.assertEqual(sorted(expected - set(rows)), [])
        self.assertEqual(sorted(set(rows) - expected), [])
        self.assertEqual(len(index["req"]), 116)
        self.assertEqual(len(index["ac"]), 28)

    def test_every_committed_registry_entry_resolves(self):
        entries = tr.load_registry(_ROOT / "docs/traceability/at-registry.json")
        gaps = []
        for at_id in entries:
            tr._registry_row(at_id, entries, _ROOT, gaps)
        self.assertEqual(gaps, [])

    def test_the_registry_aliases_point_at_ids_it_holds(self):
        entries = tr.load_registry(_ROOT / "docs/traceability/at-registry.json")
        aliases = {key: value for key, value in entries.items()
                   if value.get("status") == "alias"}
        self.assertEqual(sorted(aliases), ["RUN-5", "STO-5"])
        for key, value in aliases.items():
            self.assertIn(value["of"], entries, key)


if __name__ == "__main__":
    unittest.main()
