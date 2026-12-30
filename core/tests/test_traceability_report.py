#!/usr/bin/env python3
"""The traceability report (plan 4.3 S11-inc R7/R11; plan 5 and 5.1).

The rules are exercised on small synthetic plan and contract documents, with a
committed trace index built in the test. The data files this repo commits -- the
AT registry, the #121 dispositions, the id index and the trace index -- are held
to each other and to the repository's own tests, which is the half CI can check
without the plan and the contract; their join to those two documents is the
recorded run of `core/traceability_report.py` in the lane report.
"""
import hashlib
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

## 4. Build plan

### 4.3 Steps (hours, t = 0 at end of G0)
| Step | Deliverable | Depends | Tier |
|---|---|---|---|
| S0 | the baseline | G0 | T2 |
| S-IMP | the port | S0 | T3 |
| S1a | the resolver | S0 | T3 |
| S2 | the store | S1a | T3 |
| S4 | the registry | S2 | T3 |
| S6 | the closure | S2 | T3 |
| S7a | the governor | S2 | T3 |
| S8 | the council | S2 | T3 |

### 4.3a Interfaces fixed at S2-IF

## 5. Traceability (lesson -> requirement -> step -> acceptance test)
| # | Req | Step | AT |
|---|---|---|---|
| 2 | CLO-1, P0-c | S-IMP, S6 | close-at-own-merge refused |
| 9 | CLO-5 | S6 | healed without a re-run refused |
| 10 | CTL-5 | S4 | same-tree flip quarantined |
| 14 | CTL-1 | S4 | broken seed not live |
| R9 | STO-1 | S-IMP | probe recorded |
| OM1-01 | LED-6 | S2 | mid-turn input captured |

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


REVIEWED_IDS = ["%s#1" % one for one in (
    "CLO-1", "CLO-5", "CFG-1", "P0-c", "CTL-5", "CTL-1", "COU-2", "SES-1",
    "LED-6", "STO-1", "STO-9", "RUN-5", "RUN-1", "CTL-2", "CTL-8", "COU-4",
    "LED-1", "STO-3", "STO-4", "STO-6", "STO-7", "RUN-4", "TRK-2",
    "per-id table")] + ["CLO-1#2", "STO-1#2", "STO-1#3", "STO-1#4", "STO-1#5",
                        "STO-1#6", "STO-1#7", "STO-1#8", "STO-1#9", "STO-1#10",
                        "LED-1#5", "LED-6#6"]


def part(text, test=None, remaining=None, checked=False, checked_by=None,
         review="R-152"):
    out = {"text": text}
    if test is not None:
        out["test"] = test
    if remaining is not None:
        out["remaining"] = remaining
    if checked_by is not None:
        out["checked_by"] = checked_by
    elif checked and test is not None:
        try:
            out["checked_by"] = {"review": review, "row": "row 1",
                                 "words": "the lock check was reviewed",
                                 "test_hash": tr.test_source_hash(test, _ROOT)}
        except tr.ReportRefused:
            pass  # a ref the report is about to refuse needs no hash
    return out


def built(step, text, test, checked=True, rows=("2", "9", "14"), **overrides):
    entry = {"step": step, "status": "built", "rows": list(rows),
             "parts": [part(text, test=test, checked=checked)]}
    entry.update(overrides)
    return entry


def registry(**overrides):
    entries = {
        "CLO-1": built("S6", "close-at-own-merge",
                       "core/tests/test_state_schema.py::VersionTest"),
        "P0-c": {"step": "S0", "status": "pending"},
        "CLO-5": {"step": "S6", "status": "pending"},
        "CTL-5": {"step": "S4", "status": "pending"},
        "CTL-1": {"step": "S4", "status": "pending"},
        "STO-1": built("S-IMP", "probe recorded", "core/tests/test_paths.py",
                       rows=("R9",)),
        "LED-6": {"step": "S2", "status": "pending"},
        "COU-2": {"step": "S8", "status": "pending"},
        "SES-1": {"step": "S7a", "status": "pending"},
        "CFG-1": {"step": "S2", "status": "pending"},
        "PLN-2": {"step": "S2", "status": "pending"},
    }
    entries.update(overrides)
    return {"entries": entries}


DISPOSITIONS = {"dispositions": [
    {"ids": "R001-R003", "kind": "at", "at": "CFG-1 (S2)", "about": "x"},
    {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2 (S2)", "about": "y"},
]}


class _Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-trace-"))
        self.plan_text = PLAN
        self.plan = self.write("plan.md", PLAN)
        self.contract = self.write("contract.md", CONTRACT)
        self.registry = self.json("registry.json", registry())
        self.dispositions = self.json("dispositions.json", DISPOSITIONS)
        self.index = self.json("index.json", self.index_for(PLAN))
        reviews = self.tmp / "reviews"
        reviews.mkdir()
        (reviews / "R-152.md").write_text(
            " ".join(REVIEWED_IDS) + chr(10)
            + "the lock check was reviewed" + chr(10), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def json(self, name, data):
        return self.write(name, json.dumps(data))

    def index_for(self, plan_text):
        return {"schema_version": 1,
                "source_revision": {"revision": "test", "plan_sha256":
                                    hashlib.sha256(plan_text.encode()).hexdigest()},
                "lessons": sorted(tr.parse_lessons(plan_text), key=int),
                "extra_rows": [row["key"] for row in tr.parse_section5(plan_text)
                               if not row["key"].isdigit()],
                "five_one": [row["key"] for row in tr.parse_section51(plan_text)]}

    def report(self, **overrides):
        kwargs = dict(plan=self.plan, contract=self.contract,
                      registry=self.registry, dispositions=self.dispositions,
                      root=_ROOT, trace_index=self.index)
        kwargs.update(overrides)
        return tr.check(**kwargs)


class Lessons(_Temp):
    def test_every_in_scope_lesson_carries_its_at_id(self):
        report = self.report()
        self.assertTrue(report.ok, report.summary())
        by_key = {row.key: row for row in report.lessons}
        self.assertEqual(sorted(by_key, key=int), ["2", "9", "10", "14"])
        self.assertEqual(by_key["2"].at_ids, ["CLO-1", "P0-c"])
        self.assertEqual(by_key["9"].step, "S6")

    def test_the_summary_names_the_four_counts(self):
        report = self.report()
        line = report.summary().splitlines()[0]
        rows = len(report.lessons) + len(report.five_one) + len(report.extra)
        self.assertEqual(report.covered + report.partly + report.named
                         + report.pending, rows)
        self.assertIn("covered now %d" % report.covered, line)
        self.assertIn("partly covered %d" % report.partly, line)
        self.assertIn("named not checked %d" % report.named, line)
        self.assertIn("pending on a step %d" % report.pending, line)
        self.assertIn("gaps 0", line)
        self.assertTrue(line.startswith("NO GAPS"), line)

    def test_complete_only_when_nothing_is_pending(self):
        entries = dict(registry()["entries"])
        for name in ("P0-c", "CLO-5", "CTL-5", "CTL-1", "COU-2", "SES-1",
                     "LED-6"):
            entries[name] = built("S6", "broken seed not live",
                                  "core/tests/test_paths.py", rows=("14",))
        report = self.report(registry=self.json("r-built.json", {"entries": entries}))
        self.assertTrue(report.summary().startswith("COMPLETE"),
                        report.summary())

    def test_a_row_covered_in_part_is_partly_covered(self):
        report = self.report()
        by_key = {row.key: row for row in report.lessons}
        self.assertEqual(by_key["2"].state, "partly",
                         "CLO-1 is built, P0-c is pending")

    def test_a_lesson_absent_from_section_5_is_reported(self):
        plan_text = PLAN.replace("| 10 | CTL-5 | S4 | same-tree flip quarantined |\n", "")
        report = self.report(plan=self.write("plan-gap.md", plan_text),
                             trace_index=self.json("i2.json", self.index_for(plan_text)))
        self.assertFalse(report.ok)
        self.assertTrue(any("lesson #10" in gap for gap in report.gaps), report.gaps)

    def test_a_removed_lesson_fails_against_the_committed_index(self):
        plan_text = PLAN.replace("| 9 | Green declared before a terminal result | S3 |\n", "")
        report = self.report(plan=self.write("plan-rm.md", plan_text),
                             trace_index=self.index)
        self.assertFalse(report.ok)
        self.assertTrue(any("no longer holds lesson 9" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_row_removed_from_5_1_fails_against_the_index(self):
        plan_text = PLAN.replace(
            "| Sprint 2026-12 (R23) | COU-2 | S8 | cap replay |\n", "")
        report = self.report(plan=self.write("plan-rm2.md", plan_text),
                             trace_index=self.index)
        self.assertFalse(report.ok)
        self.assertTrue(any("no longer holds 5.1 row" in gap
                            for gap in report.gaps), report.gaps)

    def test_the_index_needs_its_source_revision(self):
        index = self.index_for(PLAN)
        index["source_revision"] = {}
        report = self.report(trace_index=self.json("i3.json", index))
        self.assertTrue(any("no source revision" in gap for gap in report.gaps))

    def test_a_changed_plan_fails_until_the_index_is_re_read(self):
        report = self.report(plan=self.write("plan-tweak.md", PLAN + "\n"))
        self.assertTrue(any("sha256" in gap for gap in report.gaps), report.gaps)

    def test_an_out_of_scope_lesson_is_not_required(self):
        report = self.report()
        self.assertFalse(any("#32" in gap for gap in report.gaps), report.gaps)

    def test_a_section_5_row_for_no_lesson_is_reported(self):
        plan_text = PLAN.replace(
            "### 5.1 Baseline traceability",
            "| 77 | OPS-1 | S9 | one action |\n\n### 5.1 Baseline traceability")
        report = self.report(plan=self.write("plan-extra.md", plan_text),
                             trace_index=self.json("i4.json", self.index_for(plan_text)))
        self.assertTrue(any("row #77" in gap for gap in report.gaps), report.gaps)

    def test_a_row_with_no_step_is_reported(self):
        plan_text = PLAN.replace("| 10 | CTL-5 | S4 | same-tree flip quarantined |",
                                 "| 10 | CTL-5 |  | same-tree flip quarantined |")
        report = self.report(plan=self.write("plan-nostep.md", plan_text),
                             trace_index=self.json("i10.json",
                                                   self.index_for(plan_text)))
        self.assertTrue(any("lesson #10 names no step" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_lesson_row_that_appears_twice_is_reported(self):
        plan_text = PLAN.replace(
            "### 5.1 Baseline traceability",
            "| 10 | CTL-1 | S4 | a second row |\n\n### 5.1 Baseline traceability")
        report = self.report(plan=self.write("plan-dup.md", plan_text),
                             trace_index=self.json("i11.json",
                                                   self.index_for(plan_text)))
        self.assertTrue(any("holds lesson #10 twice" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_row_with_no_at_id_is_reported(self):
        plan_text = PLAN.replace(
            "| 10 | CTL-5 | S4 | same-tree flip quarantined |",
            "| 10 |  | S4 | nothing |")
        report = self.report(plan=self.write("plan-empty.md", plan_text),
                             trace_index=self.json("i5.json", self.index_for(plan_text)))
        self.assertTrue(any("lesson #10 names no AT id" in gap
                            for gap in report.gaps), report.gaps)


class ExtraRows(_Temp):
    def test_every_r9_and_om1_row_is_checked(self):
        report = self.report()
        self.assertEqual(len(report.extra), 2)
        self.assertEqual([row.key for row in report.extra], ["R9", "OM1-01"])

    def test_an_extra_row_with_an_unknown_at_is_a_gap(self):
        plan_text = PLAN.replace("| OM1-01 | LED-6 | S2 | mid-turn input captured |",
                                 "| OM1-01 | ZZZ-9 | S2 | x |")
        report = self.report(plan=self.write("plan-z.md", plan_text),
                             trace_index=self.json("i6.json", self.index_for(plan_text)))
        self.assertTrue(any("ZZZ-9 has no entry" in gap for gap in report.gaps),
                        report.gaps)

    def test_an_extra_row_with_an_empty_at_is_a_gap(self):
        plan_text = PLAN.replace("| R9 | STO-1 | S-IMP | probe recorded |",
                                 "| R9 |  | S-IMP | x |")
        report = self.report(plan=self.write("plan-e.md", plan_text),
                             trace_index=self.json("i7.json", self.index_for(plan_text)))
        self.assertTrue(any("row R9 names no AT id" in gap for gap in report.gaps))


class FiveOne(_Temp):
    def test_every_row_is_listed_with_its_at(self):
        report = self.report()
        self.assertEqual(len(report.five_one), 2)
        self.assertEqual(report.five_one[0].at_ids, ["COU-2"])
        self.assertEqual(report.five_one[1].at_ids, ["SES-1"])


class ReportRefusals(_Temp):
    def test_a_contract_without_rows_is_contract_unreadable(self):
        with self.assertRaises(tr.ReportRefused) as caught:
            tr.parse_contract("no rows here")
        self.assertEqual(caught.exception.code, "contract_unreadable")

    def test_a_registry_that_is_not_entries_is_registry_invalid(self):
        path = self.write("bad-registry.json", "[]")
        with self.assertRaises(tr.ReportRefused) as caught:
            tr.load_registry(path)
        self.assertEqual(caught.exception.code, "registry_invalid")

    def test_a_skipped_list_that_is_bad_json_is_skipped_invalid(self):
        path = self.write("skipped.json", "[not json")
        with self.assertRaises(tr.ReportRefused) as caught:
            tr.load_skipped(path)
        self.assertEqual(caught.exception.code, "skipped_invalid")

    def test_a_test_that_is_not_in_the_tree_is_test_unreadable(self):
        with self.assertRaises(tr.ReportRefused) as caught:
            tr.test_source_hash(
                "core/tests/no_such.py::C::test_x", _ROOT)
        self.assertEqual(caught.exception.code, "test_unreadable")


class Registry(_Temp):
    def test_an_at_with_no_registry_entry_fails_the_report(self):
        entries = dict(registry()["entries"])
        entries.pop("CLO-5")
        report = self.report(registry=self.json("r1.json", {"entries": entries}))
        self.assertFalse(report.ok)
        self.assertTrue(any("CLO-5 has no entry" in gap for gap in report.gaps))

    def test_a_built_test_the_repo_does_not_hold_is_reported(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = built("S6", "close-at-own-merge",
                                 "core/tests/test_not_here.py")
        report = self.report(registry=self.json("r2.json", {"entries": entries}))
        self.assertTrue(any("test_not_here.py: no such file" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_word_from_a_docstring_is_not_a_test(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = built(
            "S6", "close-at-own-merge",
            "core/tests/test_traceability_report.py::brief.warranty")
        report = self.report(registry=self.json("r3.json", {"entries": entries}))
        self.assertTrue(any("no class brief" in gap for gap in report.gaps),
                        report.gaps)

    def test_a_single_name_that_is_not_a_test_or_class_is_reported(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = built(
            "S6", "close-at-own-merge",
            "core/tests/test_traceability_report.py::not_a_name")
        report = self.report(registry=self.json("r11.json", {"entries": entries}))
        self.assertTrue(any("no class or function not_a_name" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_method_outside_its_class_is_not_a_test(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = built(
            "S6", "close-at-own-merge",
            "core/tests/test_traceability_report.py::Lessons.weakened")
        report = self.report(registry=self.json("r4.json", {"entries": entries}))
        self.assertTrue(any("has no method weakened" in gap for gap in report.gaps),
                        report.gaps)

    def test_a_file_with_no_test_function_is_not_a_test(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = built("S6", "close-at-own-merge", "README.md")
        report = self.report(registry=self.json("r5.json", {"entries": entries}))
        self.assertTrue(any("not a Python test file" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_pending_entry_counts_and_needs_a_step_of_the_plan(self):
        entries = dict(registry()["entries"])
        entries["CLO-5"] = {"status": "pending", "step": "S6"}
        report = self.report(registry=self.json("r6.json", {"entries": entries}))
        self.assertTrue(report.ok, report.summary())
        self.assertGreaterEqual(report.pending_steps["S6"], 1)
        entries["CLO-5"] = {"status": "pending", "step": "nowhere"}
        report = self.report(registry=self.json("r7.json", {"entries": entries}))
        self.assertTrue(any("not a step of plan 4.3" in gap for gap in report.gaps))

    def test_a_pending_entry_without_a_step_is_reported(self):
        entries = dict(registry()["entries"])
        entries["CLO-5"] = {"status": "pending"}
        report = self.report(registry=self.json("r8.json", {"entries": entries}))
        self.assertTrue(any("CLO-5 is pending but names no step" in gap
                            for gap in report.gaps))

    def test_a_registry_status_that_is_not_a_known_one_is_reported(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "done",
                            "parts": [part("x", test="core/tests/test_paths.py")]}
        report = self.report(registry=self.json("r12.json", {"entries": entries}))
        self.assertTrue(any("CLO-1 has status 'done'" in gap
                            for gap in report.gaps), report.gaps)

    def test_an_alias_points_at_an_entry_the_registry_holds(self):
        entries = dict(registry()["entries"])
        entries["STO-9"] = {"status": "alias", "of": "STO-1"}
        plan_text = PLAN.replace("| 14 | CTL-1 | S4 | broken seed not live |",
                                 "| 14 | STO-9 | S-IMP | old name |")
        report = self.report(registry=self.json("r9.json", {"entries": entries}),
                             plan=self.write("plan-alias.md", plan_text),
                             trace_index=self.json("i8.json",
                                                   self.index_for(plan_text)))
        self.assertTrue(report.ok, report.summary())
        entries["STO-9"] = {"status": "alias", "of": "NOPE-1"}
        report = self.report(registry=self.json("r10.json", {"entries": entries}),
                             plan=self.write("plan-alias2.md", plan_text),
                             trace_index=self.json("i9.json",
                                                   self.index_for(plan_text)))
        self.assertTrue(any("alias of 'NOPE-1'" in gap for gap in report.gaps))



class Loader(unittest.TestCase):
    """Round 5: a cited test counts only if the loader really loads it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-loader-"))
        self.plan = self.tmp / "plan.md"
        self.plan.write_text(PLAN, encoding="utf-8")
        self.contract = self.tmp / "contract.md"
        self.contract.write_text(CONTRACT, encoding="utf-8")
        self.dispositions = self.tmp / "dispositions.json"
        self.dispositions.write_text(json.dumps(DISPOSITIONS), encoding="utf-8")
        self.index = self.tmp / "index.json"
        self.index.write_text(json.dumps({
            "schema_version": 1,
            "source_revision": {"revision": "test", "plan_sha256":
                                hashlib.sha256(PLAN.encode()).hexdigest()},
            "lessons": ["2", "9", "10", "14"],
            "extra_rows": ["R9", "OM1-01"],
            "five_one": ["Sprint 2026-12 (R23) / COU-2",
                         "Owner 2026-12-05 / SES-1"]}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sample(self, text, name):
        path = self.tmp / "sample" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return "sample/" + name

    def gaps_for(self, ref, name):
        registry = self.tmp / ("registry-%s.json" % name)
        registry.write_text(json.dumps({"entries": {
            "CLO-1": {"step": "S6", "status": "built",
                      "rows": ["2", "9", "14"],
                      "parts": [{"text": "close-at-own-merge", "test": ref}]}}}),
            encoding="utf-8")
        report = tr.check(plan=self.plan, contract=self.contract,
                          registry=registry, dispositions=self.dispositions,
                          root=self.tmp, trace_index=self.index)
        return report.gaps

    def test_a_class_with_real_tests_resolves(self):
        ref = self.sample("import unittest\n\n\nclass Half(unittest.TestCase):\n"
                          "    def test_one(self):\n        pass\n", "t_ok.py")
        self.assertFalse([gap for gap in self.gaps_for(ref + "::Half", "ok")
                          if "CLO-1" in gap])

    def test_a_skipped_class_is_not_a_test(self):
        ref = self.sample("import unittest\n\n\n@unittest.skip('later')\n"
                          "class Half(unittest.TestCase):\n"
                          "    def test_one(self):\n        pass\n", "t_class.py")
        gaps = self.gaps_for(ref + "::Half", "class")
        self.assertTrue(any("skipped" in gap for gap in gaps), gaps)

    def test_a_skipped_method_is_not_a_test(self):
        ref = self.sample("import unittest\n\n\nclass Half(unittest.TestCase):\n"
                          "    @unittest.skip('later')\n"
                          "    def test_one(self):\n        pass\n\n"
                          "    def test_two(self):\n        pass\n", "t_method.py")
        gaps = self.gaps_for(ref + "::Half.test_one", "method")
        self.assertTrue(any("skipped" in gap for gap in gaps), gaps)

    def test_a_class_with_no_test_methods_is_not_a_test(self):
        ref = self.sample("import unittest\n\n\nclass Half(unittest.TestCase):\n"
                          "    def helper(self):\n        pass\n", "t_none.py")
        gaps = self.gaps_for(ref + "::Half", "none")
        self.assertTrue(any("holds no test" in gap for gap in gaps), gaps)

    def test_a_helper_function_is_not_a_test(self):
        ref = self.sample("def helper():\n    pass\n", "t_helper.py")
        gaps = self.gaps_for(ref + "::helper", "helper")
        self.assertTrue(any("no class or function helper" in gap for gap in gaps),
                        gaps)

    def test_a_def_inside_a_docstring_is_not_a_test(self):
        ref = self.sample('"""A note.\n\ndef test_ghost():\n    pass\n"""\n\n'
                          "import unittest\n\n\nclass Half(unittest.TestCase):\n"
                          "    def test_one(self):\n        pass\n", "t_doc.py")
        gaps = self.gaps_for(ref + "::test_ghost", "doc")
        self.assertTrue(any("no class or function test_ghost" in gap
                            for gap in gaps), gaps)


class BuiltParts(_Temp):
    """Round 5: a built entry says which parts of the plan's sentence it covers."""

    def test_a_built_entry_without_parts_is_refused(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "built",
                            "tests": ["core/tests/test_paths.py"]}
        report = self.report(registry=self.json("rn.json", {"entries": entries}))
        self.assertTrue(any("CLO-1" in gap and "parts" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_part_with_neither_a_test_nor_a_step_is_refused(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "built", "rows": ["2", "9", "14"],
                            "parts": [{"text": "close-at-own-merge"},
                                      part("healed without a re-run",
                                           test="core/tests/test_paths.py")]}
        report = self.report(registry=self.json("rq.json", {"entries": entries}))
        self.assertTrue(any("CLO-1" in gap and "neither" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_part_with_no_plan_sentence_is_refused(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "built", "rows": ["2", "9", "14"],
                            "parts": [part("", test="core/tests/test_paths.py")]}
        report = self.report(registry=self.json("rt.json", {"entries": entries}))
        self.assertTrue(any("CLO-1" in gap and "sentence" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_part_left_to_a_later_step_makes_the_row_partly(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "built", "rows": ["2", "9", "14"], "parts": [
            part("close-at-own-merge", test="core/tests/test_paths.py",
                 checked=True),
            part("healed without a re-run", remaining="S6")]}
        report = self.report(registry=self.json("rr.json", {"entries": entries}))
        row = dict((item.key, item) for item in report.lessons)
        self.assertEqual(row["2"].state, "partly", report.summary())
        self.assertIn("S6", row["2"].detail)
        self.assertEqual(report.partly, 1)
        self.assertIn("partly covered **1**", report.brief())

    def test_a_row_resting_only_on_a_partly_entry_reads_partly(self):
        entries = dict(registry()["entries"])
        entries["CLO-5"] = {"step": "S6", "status": "built", "rows": ["2", "9", "14"], "parts": [
            part("healed without a re-run", test="core/tests/test_paths.py",
                 checked=True),
            part("healed without a re-run", remaining="S6")]}
        report = self.report(registry=self.json("rs.json", {"entries": entries}))
        row = dict((item.key, item) for item in report.lessons)
        self.assertEqual(row["9"].state, "partly", report.summary())


class Aliases(_Temp):
    def test_an_alias_takes_the_state_of_what_it_points_to(self):
        entries = dict(registry()["entries"])
        entries["STO-9"] = {"status": "alias", "of": "CLO-5"}
        plan_text = PLAN.replace("| 14 | CTL-1 | S4 | broken seed not live |",
                                 "| 14 | STO-9 | S6 | old name |")
        report = self.report(registry=self.json("ra.json", {"entries": entries}),
                             plan=self.write("plan-alias.md", plan_text),
                             trace_index=self.json("ia.json",
                                                   self.index_for(plan_text)))
        row = dict((item.key, item) for item in report.lessons)
        self.assertEqual(row["14"].state, "pending", report.summary())

    def test_an_alias_of_a_partly_entry_reads_partly(self):
        entries = dict(registry()["entries"])
        entries["CLO-1"] = {"step": "S6", "status": "built", "rows": ["2", "9", "14"], "parts": [
            part("close-at-own-merge", test="core/tests/test_paths.py",
                 checked=True),
            part("healed without a re-run", remaining="S6")]}
        entries["STO-9"] = {"status": "alias", "of": "CLO-1"}
        plan_text = PLAN.replace("| 14 | CTL-1 | S4 | broken seed not live |",
                                 "| 14 | STO-9 | S6 | old name |")
        report = self.report(registry=self.json("rb.json", {"entries": entries}),
                             plan=self.write("plan-alias2.md", plan_text),
                             trace_index=self.json("ib.json",
                                                   self.index_for(plan_text)))
        row = dict((item.key, item) for item in report.lessons)
        self.assertEqual(row["14"].state, "partly", report.summary())

    def test_an_alias_of_itself_is_refused(self):
        entries = dict(registry()["entries"])
        entries["STO-9"] = {"status": "alias", "of": "STO-9"}
        plan_text = PLAN.replace("| 14 | CTL-1 | S4 | broken seed not live |",
                                 "| 14 | STO-9 | S6 | old name |")
        report = self.report(registry=self.json("rc.json", {"entries": entries}),
                             plan=self.write("plan-alias3.md", plan_text),
                             trace_index=self.json("ic.json",
                                                   self.index_for(plan_text)))
        self.assertTrue(any("cycle" in gap for gap in report.gaps), report.gaps)


class Issue121(_Temp):
    def test_every_id_has_exactly_one_disposition(self):
        report = self.report()
        self.assertEqual([row.key for row in report.issue121],
                         ["R001", "R002", "R003", "AC01", "AC02"])

    def test_a_disposition_at_id_that_does_not_resolve_is_a_gap(self):
        dispositions = self.json("d1.json", {"dispositions": [
            {"ids": "R001", "kind": "at", "at": "NOPE-99 (S-nowhere)"},
            {"ids": "R002-R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertFalse(report.ok)
        self.assertTrue(any("R001 names the AT NOPE-99" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_disposition_that_is_not_an_at_id_is_a_gap(self):
        dispositions = self.json("d2.json", {"dispositions": [
            {"ids": "R001", "kind": "at", "at": "the per-step rows"},
            {"ids": "R002-R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertTrue(any("R001 is an AT disposition with no AT id" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_gap_disposition_is_reported_and_fails(self):
        dispositions = self.json("d3.json", {"dispositions": [
            {"ids": "R001", "kind": "gap", "about": "the plan gives it no AT"},
            {"ids": "R002-R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertFalse(report.ok)
        self.assertTrue(any("R001: the table records that the plan gives it no AT"
                            in gap for gap in report.gaps), report.gaps)

    def test_a_deferral_drop_or_supersession_needs_its_source(self):
        dispositions = self.json("d4.json", {"dispositions": [
            {"ids": "R001", "kind": "deferral", "deferral": "3.8: row", "trigger": "t"},
            {"ids": "R002", "kind": "drop", "drop": "D-11"},
            {"ids": "R003", "kind": "superseded", "superseded": "2026-12-04"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertTrue(report.ok, report.summary())
        statuses = {row.key: row.state for row in report.issue121}
        self.assertEqual(statuses["R001"], "deferral")
        dispositions = self.json("d5.json", {"dispositions": [
            {"ids": "R001", "kind": "deferral", "deferral": "because"},
            {"ids": "R002-R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertTrue(any("deferral with no row or trigger" in gap
                            for gap in report.gaps), report.gaps)

    def test_an_id_with_no_disposition_is_reported_and_fails(self):
        dispositions = self.json("d6.json", {"dispositions": [
            {"ids": "R001-R002", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        report = self.report(dispositions=dispositions)
        self.assertFalse(report.ok)
        self.assertTrue(any("R003 has no disposition" in gap for gap in report.gaps))

    def test_a_disposition_for_an_unknown_id_is_refused(self):
        dispositions = self.json("d7.json", {"dispositions": [
            {"ids": "R001-R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"},
            {"ids": "R999", "kind": "at", "at": "CFG-1"}]})
        with self.assertRaises(tr.ReportRefused) as ctx:
            self.report(dispositions=dispositions)
        self.assertEqual(ctx.exception.code, "disposition_unknown_id")

    def test_a_duplicate_disposition_is_refused(self):
        dispositions = self.json("d8.json", {"dispositions": [
            {"ids": "R001", "kind": "at", "at": "CFG-1"},
            {"ids": "R001-R002", "kind": "at", "at": "CFG-1"},
            {"ids": "R003", "kind": "at", "at": "CFG-1"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2"}]})
        with self.assertRaises(tr.ReportRefused) as ctx:
            self.report(dispositions=dispositions)
        self.assertEqual(ctx.exception.code, "disposition_duplicate")


class PerIdTable(_Temp):
    def test_a_table_row_that_records_gaps_is_not_covered(self):
        entries = dict(registry()["entries"])
        entries["per-id table"] = built(
            "S11-inc", "every id has a disposition",
            "core/tests/test_traceability_report.py::Issue121."
            "test_every_id_has_exactly_one_disposition",
            rows=("R001-R116, AC01-AC27 / per-id table",))
        text = PLAN.replace(
            "| Owner 2026-12-05 | SES-1 | S3, S7a | contract test |",
            "| R001-R116, AC01-AC27 | per-id table | S11-inc | "
            "every id has a disposition |")
        dispositions = {"dispositions": [
            {"ids": "R001", "kind": "at", "at": "CFG-1 (S2)", "about": "x"},
            {"ids": "R002", "kind": "gap", "about": "no plan AT"},
            {"ids": "R003", "kind": "at", "at": "CFG-1 (S2)", "about": "x"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2 (S2)", "about": "y"}]}
        report = self.report(registry=self.json("rp2.json", {"entries": entries}),
                             plan=self.write("plan-pid.md", text),
                             dispositions=self.json("d-perid.json", dispositions),
                             trace_index=self.json("i-pid.json",
                                                   self.index_for(text)))
        row = [item for item in report.five_one if item.at_ids == ["per-id table"]][0]
        # the state comes from the parts (both checked here) and the gap is
        # carried beside it, never used to lift or lower it
        self.assertEqual(row.state, "covered", report.summary())
        self.assertIn("R002", row.detail)
        self.assertIn("gaps 1", row.detail)
        self.assertFalse(report.ok)


    def test_a_disposition_shows_what_its_at_reaches_not_the_word_at(self):
        report = self.report()
        by_id = dict((row.key, row) for row in report.issue121)
        self.assertEqual(by_id["R001"].state, "pending", by_id["R001"].state)
        self.assertIn("at CFG-1", by_id["R001"].detail)
        self.assertEqual(by_id["AC01"].state, "pending", by_id["AC01"].state)

    def test_a_disposition_on_a_named_at_reads_named_not_covered(self):
        entries = dict(registry()["entries"])
        entries["CFG-1"] = built("S6", "broken seed not live",
                                 "core/tests/test_paths.py", checked=False,
                                 rows=("14",))
        report = self.report(registry=self.json("rp3.json", {"entries": entries}))
        by_id = dict((row.key, row) for row in report.issue121)
        self.assertEqual(by_id["R001"].state, "named", by_id["R001"].state)


SAMPLE = ("import unittest\n\n\nclass Half(unittest.TestCase):\n"
          "    def test_one(self):\n        pass\n")


class PartStates(_Temp):
    """Round 6: a part is remaining, named or checked -- never declared shown."""

    def setUp(self):
        super().setUp()
        self.tests = self.tmp / "sample"
        self.tests.mkdir()
        (self.tests / "test_part.py").write_text(SAMPLE, encoding="utf-8")
        # lesson #2 rests on CLO-1 alone here, so its state is CLO-1's state
        text = PLAN.replace("| 2 | CLO-1, P0-c | S-IMP, S6 | close-at-own-merge refused |",
                            "| 2 | CLO-1 | S6 | close-at-own-merge refused |")
        self.plan = self.write("plan-parts.md", text)
        self.index = self.json("i-parts.json", self.index_for(text))

    def entry(self, *parts, **overrides):
        body = {"step": "S6", "status": "built", "rows": ["2", "9"],
                "parts": list(parts)}
        body.update(overrides)
        return self.json("rp-%d.json" % abs(hash(repr(parts))),
                         {"entries": {"CLO-1": body}})

    def state(self, *parts, **overrides):
        report = self.report(registry=self.entry(*parts, **overrides),
                             root=self.tmp)
        return dict((row.key, row) for row in report.lessons)["2"], report

    def test_a_part_with_an_unknown_step_is_refused(self):
        _, report = self.state(part("close-at-own-merge", remaining="S99"))
        self.assertTrue(any("S99" in gap and "CLO-1" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_named_part_is_not_covered(self):
        row, report = self.state(part("close-at-own-merge",
                                      test="sample/test_part.py::Half"))
        self.assertEqual(row.state, "named", report.summary())
        self.assertEqual(report.covered, 0)
        self.assertEqual(report.named, 1)
        self.assertIn("named not checked **1**", report.brief())

    def test_a_checked_part_needs_the_review_and_the_hash(self):
        ref = "sample/test_part.py::Half"
        row, report = self.state(part("close-at-own-merge", test=ref,
                                      checked_by={"review": "R-152", "row": "row 1", "words": "the lock check was reviewed"}))
        self.assertEqual(row.state, "named", report.summary())

    def test_a_changed_test_source_demotes_a_checked_part_by_itself(self):
        ref = "sample/test_part.py::Half"
        digest = tr.test_source_hash(ref, self.tmp)
        row, report = self.state(part("close-at-own-merge", test=ref,
                                      checked_by={"review": "R-152", "row": "row 1", "words": "the lock check was reviewed",
                                                  "test_hash": digest}))
        self.assertEqual(row.state, "covered", report.summary())
        (self.tests / "test_part.py").write_text(
            SAMPLE.replace("pass", "self.assertTrue(True)"), encoding="utf-8")
        row, report = self.state(part("close-at-own-merge", test=ref,
                                      checked_by={"review": "R-152", "row": "row 1", "words": "the lock check was reviewed",
                                                  "test_hash": digest}))
        self.assertEqual(row.state, "named", report.summary())
        self.assertTrue(any("source changed" in note for note in report.notes),
                        report.notes)

    def test_a_row_with_one_checked_part_of_two_is_partly(self):
        ref = "sample/test_part.py::Half"
        digest = tr.test_source_hash(ref, self.tmp)
        row, report = self.state(
            part("close-at-own-merge", test=ref,
                 checked_by={"review": "R-152", "row": "row 1", "words": "the lock check was reviewed", "test_hash": digest}),
            part("healed without a re-run", remaining="S6"))
        self.assertEqual(row.state, "partly", report.summary())
        self.assertEqual((report.covered, report.partly), (0, 1))

    def test_a_row_with_every_part_checked_is_covered(self):
        ref = "sample/test_part.py::Half"
        digest = tr.test_source_hash(ref, self.tmp)
        row, report = self.state(part("close-at-own-merge", test=ref,
                                      checked_by={"review": "R-152", "row": "row 1", "words": "the lock check was reviewed",
                                                  "test_hash": digest}))
        self.assertEqual(row.state, "covered", report.summary())
        self.assertEqual(report.covered, 1)

    def test_a_review_file_beside_the_registry_names_the_reader(self):
        """S11f-A: the second readers' own files are the reviews; a row is named."""
        ref = "sample/test_part.py::Half"
        digest = tr.test_source_hash(ref, self.tmp)
        (self.tmp / "reviews" / "second-abde.md").write_text(
            "second reader" + chr(10) + "- part: CLO-1#1" + chr(10)
            + "the lock check was reviewed" + chr(10), encoding="utf-8")
        row, report = self.state(part(
            "close-at-own-merge", test=ref,
            checked_by={"review": "second-abde.md", "row": "row 1",
                        "words": "the lock check was reviewed",
                        "test_hash": digest}))
        self.assertEqual(row.state, "covered", report.summary())

    def test_a_review_without_its_row_is_named_not_checked(self):
        ref = "sample/test_part.py::Half"
        digest = tr.test_source_hash(ref, self.tmp)
        row, report = self.state(part(
            "close-at-own-merge", test=ref,
            checked_by={"review": "R-152",
                        "words": "the lock check was reviewed",
                        "test_hash": digest}))
        self.assertEqual(row.state, "named", report.summary())
        self.assertTrue(any("row" in note for note in report.notes), report.notes)

    def test_a_paraphrased_part_is_refused(self):
        _, report = self.state(part("closing happens at the merge itself",
                                    remaining="S6"))
        self.assertTrue(any("quote" in gap and "CLO-1" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_skipped_test_from_the_run_demotes_a_checked_part(self):
        ref = "sample/test_part.py::Half"
        digest = tr.test_source_hash(ref, self.tmp)
        skipped = self.json("skipped.json", ["test_part.Half"])
        report = tr.check(plan=self.plan, contract=self.contract,
                          registry=self.entry(
                              part("close-at-own-merge", test=ref,
                                   checked_by={"review": "R-152", "row": "row 1", "words": "the lock check was reviewed",
                                               "test_hash": digest})),
                          dispositions=self.dispositions, root=self.tmp,
                          trace_index=self.index, skipped=skipped)
        row = dict((item.key, item) for item in report.lessons)["2"]
        self.assertEqual(row.state, "named", report.summary())
        self.assertTrue(any("skipped" in note for note in report.notes),
                        report.notes)


class WasIds(_Temp):
    def test_the_was_form_counts_only_where_the_registry_lists_it(self):
        entries = dict(registry()["entries"])
        entries["RUN-5"] = built("S1b", "lock mismatch refuses launch",
                                 "core/tests/test_paths.py",
                                 rows=("row / RUN-1 (was RUN-5)",))
        entries["RUN-1"] = {"step": "S10", "status": "pending",
                            "parts": [part("missing credential fails before launch",
                                           remaining="S10")]}
        plan_text = PLAN.replace(
            "| Owner 2026-12-05 | SES-1 | S3, S7a | contract test |",
            "| row | RUN-1 (was RUN-5) | S1b | lock mismatch refuses launch |")
        index = self.index_for(plan_text)
        listed = self.json("r-was.json", {
            "was_ids": {"RUN-1 (was RUN-5)": "RUN-5"}, "entries": entries})
        report = self.report(registry=listed,
                             plan=self.write("plan-was.md", plan_text),
                             trace_index=self.json("i-was.json", index))
        row = [item for item in report.five_one if "RUN-1" in item.key][0]
        self.assertEqual(row.at_ids, ["RUN-5"], row.at_ids)
        unlisted = self.json("r-was2.json", {"entries": entries})
        report = self.report(registry=unlisted,
                             plan=self.write("plan-was2.md", plan_text),
                             trace_index=self.json("i-was2.json", index))
        row = [item for item in report.five_one if "RUN-1" in item.key][0]
        self.assertEqual(sorted(row.at_ids), ["RUN-1", "RUN-5"], row.at_ids)


class Cycles(_Temp):
    def test_an_alias_cycle_is_refused_and_names_its_links(self):
        entries = dict(registry()["entries"])
        entries["STO-8"] = {"status": "alias", "of": "STO-9"}
        entries["STO-9"] = {"status": "alias", "of": "STO-8"}
        plan_text = PLAN.replace("| 14 | CTL-1 | S4 | broken seed not live |",
                                 "| 14 | STO-8 | S6 | old name |")
        report = self.report(registry=self.json("r-cyc.json", {"entries": entries}),
                             plan=self.write("plan-cyc.md", plan_text),
                             trace_index=self.json("i-cyc.json",
                                                   self.index_for(plan_text)))
        self.assertTrue(any("cycle" in gap and "STO-8" in gap
                            for gap in report.gaps), report.gaps)


class Exits(_Temp):
    """The command and the word: a gap exits non-zero, named is not COMPLETE."""

    def test_a_report_with_gaps_exits_one_and_a_clean_one_exits_zero(self):
        entries = dict(registry()["entries"])
        clean = self.report(registry=self.json("r-ok.json", {"entries": entries}))
        self.assertTrue(clean.ok, clean.summary())
        bad = dict(entries)
        bad["CLO-5"] = {"step": "S99", "status": "pending"}
        code = tr.main(["--plan", str(self.plan), "--contract", str(self.contract),
                        "--registry", str(self.json("r-bad.json", {"entries": bad})),
                        "--dispositions", str(self.dispositions),
                        "--trace-index", str(self.index), "--root", str(_ROOT)])
        self.assertEqual(code, 1)

    def test_named_parts_alone_are_not_complete(self):
        entries = dict(registry()["entries"])
        for name in entries:
            entries[name] = built("S6", "close-at-own-merge",
                                  "core/tests/test_paths.py")
        entries["CLO-1"] = built("S6", "close-at-own-merge",
                                 "core/tests/test_paths.py", checked=False)
        text = PLAN.replace(
            "| 2 | CLO-1, P0-c | S-IMP, S6 | close-at-own-merge refused |",
            "| 2 | CLO-1 | S6 | close-at-own-merge refused |")
        report = self.report(registry=self.json("r-named.json", {"entries": entries}),
                             plan=self.write("plan-named.md", text),
                             trace_index=self.json("i-named.json",
                                                   self.index_for(text)))
        line = report.summary().splitlines()[0]
        self.assertGreater(report.named, 0)
        self.assertEqual(report.pending, 0, report.summary())
        self.assertTrue(line.startswith("NO GAPS"), line)
        self.assertIn("named not checked %d" % report.named, line)

    def test_a_cited_module_that_exits_is_a_gap_not_an_exit(self):
        sample = self.tmp / "sample"
        sample.mkdir()
        (sample / "test_exit.py").write_text(
            "import sys" + chr(10) + "sys.exit(3)" + chr(10), encoding="utf-8")
        registry = self.json("r-exit.json", {"entries": {"CLO-1": {
            "step": "S6", "status": "built", "rows": ["2", "9", "14"],
            "parts": [{"text": "close-at-own-merge",
                       "test": "sample/test_exit.py::Half"}]}}})
        report = self.report(registry=registry, root=self.tmp)
        self.assertTrue(any("cannot be imported" in gap for gap in report.gaps),
                        report.gaps)


class WholePath(_Temp):
    """Round 8: the checked path end to end, and what unittest really prints."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp
        self.sample = self.tmp / "sample"
        self.sample.mkdir()
        (self.sample / "test_ok.py").write_text(
            "import unittest" + chr(10) + chr(10) + chr(10)
            + "class Half(unittest.TestCase):" + chr(10)
            + "    def test_one(self):" + chr(10) + "        pass" + chr(10),
            encoding="utf-8")
        text = PLAN.replace(
            "| 2 | CLO-1, P0-c | S-IMP, S6 | close-at-own-merge refused |",
            "| 2 | CLO-1 | S6 | close-at-own-merge refused |")
        self.plan = self.write("plan-full.md", text)
        self.index = self.json("i-full.json", self.index_for(text))
        reviews = self.tmp / "reviews"
        reviews.mkdir(exist_ok=True)
        (reviews / "R-152.md").write_text(
            "CLO-1#1" + chr(10) + "the lock check was reviewed" + chr(10),
            encoding="utf-8")

    def registry_for(self, ref, name="r-full.json"):
        digest = tr.test_source_hash(ref, self.root)
        return self.json(name, {"entries": {"CLO-1": {
            "step": "S6", "status": "built", "rows": ["2"],
            "parts": [{"text": "close-at-own-merge", "test": ref,
                       "checked_by": {"review": "R-152", "row": "row 1",
                                      "words": "the lock check was reviewed",
                                      "test_hash": digest}}]}}})

    def report_for(self, ref):
        return self.report(registry=self.registry_for(ref), root=self.root,
                           plan=self.plan, trace_index=self.index)

    def test_a_method_part_hashes_and_reads_checked(self):
        ref = "sample/test_ok.py::Half.test_one"
        report = self.report_for(ref)
        row = dict((item.key, item) for item in report.lessons)["2"]
        self.assertEqual(row.state, "covered", report.summary())

    def test_one_changed_line_demotes_to_named_with_its_note(self):
        ref = "sample/test_ok.py::Half.test_one"
        registry = self.registry_for(ref)          # the hash of the first source
        self.assertEqual(self.report(registry=registry, root=self.root,
                                     plan=self.plan,
                                     trace_index=self.index).covered, 1)
        path = self.sample / "test_ok.py"
        path.write_text(path.read_text(encoding="utf-8").replace(
            "pass", "self.assertTrue(True)"), encoding="utf-8")
        report = self.report(registry=registry, root=self.root,
                             plan=self.plan, trace_index=self.index)
        row = dict((item.key, item) for item in report.lessons)["2"]
        self.assertEqual(row.state, "named", report.summary())
        self.assertTrue(any("source changed" in note for note in report.notes),
                        report.notes)
        self.assertIn("source changed", report.brief())

    def test_a_part_that_cannot_be_hashed_is_a_gap_not_an_end(self):
        ref = "sample/test_ok.py::Half.test_one"
        registry = self.registry_for(ref, name="r-gone.json")
        (self.sample / "test_ok.py").unlink()
        report = self.report(registry=registry, root=self.root,
                             plan=self.plan, trace_index=self.index)
        self.assertTrue(any("CLO-1 part 1" in gap for gap in report.gaps),
                        report.gaps)

    def test_a_quote_from_another_row_is_refused(self):
        registry = self.json("r-other.json", {"entries": {"CLO-1": {
            "step": "S6", "status": "built", "rows": ["9"],
            "parts": [{"text": "close-at-own-merge", "remaining": "S6"}]}}})
        report = self.report(registry=registry, plan=self.plan,
                             trace_index=self.index)
        self.assertTrue(any("not a quote of its own row" in gap
                            for gap in report.gaps), report.gaps)

    def test_a_review_file_is_needed_even_with_the_right_hash(self):
        ref = "sample/test_ok.py::Half.test_one"
        digest = tr.test_source_hash(ref, self.root)
        for name in ("R-152.md",):
            (self.tmp / "reviews" / name).unlink()
        registry = self.json("r-noreview.json", {"entries": {"CLO-1": {
            "step": "S6", "status": "built", "rows": ["2"],
            "parts": [{"text": "close-at-own-merge", "test": ref,
                       "checked_by": {"review": "R-152", "row": "row 1",
                                      "words": "the lock check was reviewed",
                                      "test_hash": digest}}]}}})
        report = self.report(registry=registry, root=self.root,
                             plan=self.plan, trace_index=self.index)
        row = dict((item.key, item) for item in report.lessons)["2"]
        self.assertEqual(row.state, "named", report.summary())
        self.assertTrue(any("no review file" in note for note in report.notes),
                        report.notes)

    def test_a_short_quote_is_refused(self):
        registry = self.json("r-short.json", {"entries": {"CLO-1": {
            "step": "S6", "status": "built", "rows": ["2"],
            "parts": [{"text": "own-merge", "remaining": "S6"}]}}})
        report = self.report(registry=registry, plan=self.plan,
                             trace_index=self.index)
        self.assertTrue(any("too short" in gap for gap in report.gaps),
                        report.gaps)

    def test_the_skip_forms_unittest_prints_are_read(self):
        import unittest as _u
        sample = self.tmp / "sample2"
        sample.mkdir()
        (sample / "test_skip.py").write_text(
            "import unittest" + chr(10) + chr(10) + chr(10)
            + "class Skipped(unittest.TestCase):" + chr(10)
            + "    @unittest.skip('known')" + chr(10)
            + "    def test_one(self):" + chr(10) + "        pass" + chr(10),
            encoding="utf-8")
        sys.path.insert(0, str(sample))
        try:
            import test_skip as module
            import importlib
            importlib.reload(module)
            seen = []

            class Collector(_u.TextTestRunner):
                pass

            class Result(_u.TestResult):
                def addSkip(self, test, reason):
                    seen.append(str(test))
                    super().addSkip(test, reason)

            _u.TextTestRunner(resultclass=Result, stream=open(
                self.tmp / "out.txt", "w")).run(
                _u.TestLoader().loadTestsFromModule(module))
        finally:
            sys.path.remove(str(sample))
        self.assertTrue(seen)
        for printed in seen:
            self.assertTrue(
                tr._is_skipped("Skipped.test_one", "sample2/test_skip.py",
                               [printed]), printed)
        self.assertFalse(tr._is_skipped("Skipped.test_one", "sample2/test_skip.py",
                                        ["Other.test_one"]))
        self.assertFalse(tr._is_skipped("Skipped.test_one", "sample2/test_skip.py",
                                        ["test_one"]))

    def test_a_skip_with_the_package_path_is_read_in_every_form(self):
        ref, path = "CliTest.test_x", "core/tests/test_preflight.py"
        for form in ("core.tests.test_preflight.CliTest.test_x",
                     "test_x (core.tests.test_preflight.CliTest)",
                     "test_x (core.tests.test_preflight.CliTest.test_x)",
                     "setUpClass (core.tests.test_preflight.CliTest)",
                     "setUpModule (core.tests.test_preflight)",
                     "test_x (core.tests.test_preflight.CliTest) [a subTest]"):
            self.assertTrue(tr._is_skipped(ref, path, [form]), form)
        for other in ("other_test_preflight.CliTest.test_x", "test_x",
                      "core.tests.test_other.CliTest.test_x"):
            self.assertFalse(tr._is_skipped(ref, path, [other]), other)


class Cwd(_Temp):
    def test_the_defaults_follow_the_root_not_the_folder(self):
        import os
        root = self.tmp
        data = root / "docs" / "traceability"
        data.mkdir(parents=True)
        shutil.copy(self.registry, data / "at-registry.json")
        shutil.copy(self.dispositions, data / "issue121-dispositions.json")
        shutil.copy(self.index, data / "plan-trace-index.json")
        (data / "issue121-ids.json").write_text(json.dumps(
            {"req": {"R001": 5, "R002": 62, "R003": 68}, "ac": ["AC01", "AC02"]}),
            encoding="utf-8")
        elsewhere = root / "elsewhere"
        elsewhere.mkdir()
        before = os.getcwd()
        os.chdir(elsewhere)
        try:
            code = tr.main(["--plan", str(self.plan), "--contract",
                            str(self.contract), "--root", str(root)])
        finally:
            os.chdir(before)
        # the fault was exit 2 (id_index_missing): every default is found here
        self.assertNotEqual(code, 2)
        self.assertIn(code, (0, 1))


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


class CommittedData(_Temp):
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

    def test_a_committed_gap_is_named_and_never_counts_as_coverage(self):
        """Per-id table rows 22/23: a gap row is named, never coverage.

        The committed table holds none now — the four rows this test once named
        are receipts (the next test) — so the rule is shown on a planted gap:
        the report names it, its row's state is `gap` (never `covered`), and the
        report fails. Removing that reading turns this red.
        """
        committed = tr.load_dispositions(
            _ROOT / "docs/traceability/issue121-dispositions.json")
        gaps = sorted(row_id for row_id, row in committed.items()
                      if row.get("kind") == "gap")
        self.assertEqual(gaps, [])
        planted = self.json("d-gap.json", {"dispositions": [
            {"ids": "R001", "kind": "gap", "about": "the plan gives it no AT"},
            {"ids": "R002-R003", "kind": "at", "at": "CFG-1 (S2)"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2 (S2)"}]})
        report = self.report(dispositions=planted)
        self.assertFalse(report.ok)
        self.assertTrue(any("R001: the table records that the plan gives it no AT"
                            in gap for gap in report.gaps), report.gaps)
        row = {item.key: item for item in report.issue121}["R001"]
        self.assertEqual(row.state, "gap", row.state)

    def test_the_four_former_gaps_are_receipts_void_until_one_is_valid(self):
        """AC15, AC16, R089, R102: receipts, VOID, and never coverage.

        Each names revision 22f118e and the files that void it; the CI workflow
        and the baseline records have changed since, so the product must show
        each VOID with the file that changed it. Through a report built on one
        of those rows, the row is `receipt_void`, named in `void_receipts`, and
        the summary counts it as a receipt, not as covered.
        """
        committed = tr.load_dispositions(
            _ROOT / "docs/traceability/issue121-dispositions.json")
        former = ("AC15", "AC16", "R089", "R102")
        for key in former:
            self.assertEqual(committed[key].get("kind"), "receipt", key)
        now = lambda revision: tr.changed_since(_ROOT, revision)   # noqa: E731
        for key in former:
            voiding, why = tr.receipt_standing(committed[key], now)
            self.assertTrue(voiding, why)
            self.assertIn(key, why)
        row = dict(committed["AC15"], ids="R001")
        planted = self.json("d-receipt.json", {"dispositions": [
            row,
            {"ids": "R002-R003", "kind": "at", "at": "CFG-1 (S2)"},
            {"ids": "AC01-AC02", "kind": "at", "at": "PLN-2 (S2)"}]})
        report = self.report(dispositions=planted, changed_since=now)
        state = {item.key: item.state for item in report.issue121}
        self.assertEqual(state["R001"], "receipt_void", state["R001"])
        self.assertEqual(report.receipts, 1)
        self.assertEqual(len(report.void_receipts), 1)
        self.assertIn("R001", report.void_receipts[0])
        self.assertIn("receipts 1 (1 void)", report.summary())

    def test_every_committed_registry_entry_resolves_or_is_pending(self):
        entries = tr.load_registry(
            _ROOT / "docs/traceability/at-registry.json")["entries"]
        steps = ["S0", "S-IMP", "V1", "S3", "FS", "S-FX", "S1a", "S1b", "S2",
                 "S2-IF", "S4", "S5", "S6", "S7a", "S7b", "S8", "S9", "S10",
                 "S-PLN", "S-E2Ea", "S-E2Eb", "S11-inc", "S11f"]
        gaps, pending = [], {}
        for at_id in entries:
            tr._registry_row(at_id, entries, _ROOT, steps, gaps, pending)
        self.assertEqual(gaps, [])

    def test_every_at_id_the_dispositions_use_is_in_the_registry(self):
        entries = tr.load_registry(
            _ROOT / "docs/traceability/at-registry.json")["entries"]
        rows = tr.load_dispositions(
            _ROOT / "docs/traceability/issue121-dispositions.json")
        used = set()
        for row in rows.values():
            used |= set(tr.req_ids(row.get("at") or ""))
        self.assertEqual(sorted(used - set(entries)), [])

    def test_the_registry_aliases_point_at_ids_it_holds(self):
        entries = tr.load_registry(
            _ROOT / "docs/traceability/at-registry.json")["entries"]
        aliases = {key: value for key, value in entries.items()
                   if value.get("status") == "alias"}
        for key, value in aliases.items():
            self.assertIn(value["of"], entries, key)

    def test_the_trace_index_carries_its_source_revision(self):
        index = json.loads((_ROOT / "docs/traceability/plan-trace-index.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual(index["source_revision"]["revision"], "Rev 24 (2026-12-05)")
        self.assertRegex(index["source_revision"]["plan_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(len(index["lessons"]), 63)
        self.assertEqual(len(index["extra_rows"]), 14)
        self.assertEqual(len(index["five_one"]), 37)

    def test_a_checked_part_has_no_remaining_and_a_test_is_a_list(self):
        """audit-ja7 2.2/2.4: the rows' own shape, held by the registry.

        A `checked` part carries no `remaining` (its status would contradict the
        field), and every `test` is a list of strings — CTL-1 part 7 (the R11
        clause "a module reached but with its result unused…") stored a bare
        string, which a reader that iterates the field walks character by
        character.
        """
        registry = json.loads((_ROOT / "docs/traceability/at-registry.json")
                              .read_text(encoding="utf-8"))
        problems = []
        for at_id, entry in registry["entries"].items():
            for index, part in enumerate(entry.get("parts") or [], 1):
                refs = part.get("test")
                if refs is not None and not isinstance(refs, list):
                    problems.append("%s#%d: test is %r, not a list"
                                    % (at_id, index, type(refs).__name__))
                if part.get("checked_by") and part.get("remaining"):
                    problems.append("%s#%d: checked and still remaining on %r"
                                    % (at_id, index, part.get("remaining")))
        self.assertEqual(problems, [], problems)
    def test_a_recorded_check_is_one_the_report_accepts(self):
        """Every `checked_by` in the committed registry is one the report accepts.

        A part that carries `checked_by` but that the shipped report demotes --
        the review's words not in its own file, the review file not beside the
        registry, a test source that moved since the hash was recorded -- is a
        check nobody can see: the report prints it `named` and never counts it.
        The state is read from the report's own `_part_state`, not from a copy of
        its rule; on the unrepaired registry of 2026-12-30 this named 43 parts.
        """
        entries = tr.load_registry(
            _ROOT / "docs/traceability/at-registry.json")["entries"]
        reviews = _ROOT / "docs/traceability/reviews"
        steps = ["S0", "S-IMP", "V1", "S3", "FS", "S-FX", "S1a", "S1b", "S2",
                 "S2-IF", "S4", "S5", "S6", "S7a", "S7b", "S8", "S9", "S10",
                 "S-PLN", "S-E2Ea", "S-E2Eb", "S11-inc", "S11f"]
        refused = []
        for at_id, entry in entries.items():
            for index, part in enumerate(entry.get("parts") or [], 1):
                if not part.get("checked_by") or part.get("receipt") \
                        or part.get("remaining"):
                    continue
                notes, gaps = [], []
                state = tr._part_state(part, at_id, index, _ROOT, "", steps, (),
                                       notes, gaps, reviews=reviews)
                if state != tr.CHECKED:
                    refused.append("%s#%d: %s" % (at_id, index,
                                                  "; ".join(notes + gaps)))
        self.assertEqual(refused, [], chr(10).join(refused))


if __name__ == "__main__":
    unittest.main()
