#!/usr/bin/env python3
"""P4 (S5): the admission check into `main`, and the governor's call into the train.

The A/B verdict is read through S10-C's entry point over a joined record the test
builds (the same shape `scripts/run_report.py join` writes). What is held: no
verdict, no check; a verdict that is not a pass gives nothing; a head that moved,
a source that is not the registered branch, or a merge tree another tree than the
tested one also gives nothing; the previous sprint's admission does not void the
next unchanged PR; and the harness never merges `main`.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import importlib.util
import dataclasses
import json
import sys
import unittest

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import admission  # noqa: E402
import evidence  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import inventory  # noqa: E402
import suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402
import train as train_module  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "s5_fake_code_host3",
    REPO_ROOT / "core" / "tests" / "fakes" / "fake_code_host.py")
fake = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake)

HEAD = fake.HEAD_SHA
BASE = fake.BASE_SHA
TREE = "tree-head"


def record(verdict="PASS", head=HEAD, tree=TREE, **over):
    """The verdict as S10-C's entry point answers it: the gate's own shape."""
    return admission.judged(verdict, tree, head)


class Bed:
    def __init__(self):
        self.host = fake.FakeCodeHost()
        for _path, _text in suite.files_for(("suites",)).items():
            self.host.blobs[(BASE, _path)] = _text.encode("utf-8")
        self.host.runs = {"run-b": ifc.RunView(
            "run-b", HEAD, "success", jobs=("suites:success",),
            started_at="2026-12-24T11:00:00Z")}
        self.host.refs["integration/s2"] = HEAD
        self.host.refs["main"] = BASE
        self.number = self.host.open_pr("integration/s2", "main", "admission",
                                        "the sprint", "bvh:admission")
        self.host.trees[HEAD] = TREE
        self.host.trees[BASE] = "tree-main"
        # the host has computed the merge result, on the head's tree
        self.host.prs[self.number] = dataclasses.replace(
            self.host.prs[self.number], merge_sha=HEAD)

    def read(self):
        return evidence.read(self.host, self.number)

    def cfg(self, **over):
        one = {"inventory": inventory.read(self.host, "main"),
               "diff_paths": (), "texts": (), "receipts": (),
               "check_authors": {}, "rulings": (), "accounts_given": True,
               "agent_accounts": ("agent-bot",),
               "governor_accounts": ("governor",),
               "registered_branch": "integration/s2", "sprint": "s2",
               "contains": True}
        one.update(over)
        return one


class Verdict(unittest.TestCase):
    def test_a_pass_names_its_tree_and_head(self):
        verdict, tree, head, reasons = admission.verdict_of(record())
        self.assertEqual((verdict, tree, head), ("PASS", TREE, HEAD))
        self.assertEqual(reasons, [])

    def test_no_record_is_no_verdict(self):
        verdict, tree, head, reasons = admission.verdict_of(None)
        self.assertEqual([one.code for one in reasons], ["verdict_missing"])

    def test_a_verdict_without_a_tree_is_no_verdict(self):
        one = admission.judged("PASS", "")
        self.assertEqual([reason.code for reason in one.reasons],
                         ["verdict_missing"])

    def test_a_record_the_judge_refuses_is_no_verdict(self):
        verdict, tree, head, reasons = admission.verdict_of(
            {"schema": "bvh.ab.record/1"})
        self.assertIn("verdict_missing", [one.code for one in reasons])

    def test_a_verdict_that_is_not_a_pass_is_not_a_check(self):
        for value in ("FAIL", "NOT_MEASURED", "INCOMPLETE"):
            one = admission.check(Bed().read(), record(verdict=value),
                                  Bed().cfg())
            self.assertIn("verdict_failed", one.codes, value)
            self.assertFalse(one.approved, value)


class Main(unittest.TestCase):
    def test_a_pass_on_the_tested_tree_gives_the_check(self):
        bed = Bed()
        one = admission.check(bed.read(), record(), bed.cfg())
        self.assertTrue(one.approved, one.as_dict())
        self.assertEqual(one.tested_tree, TREE)

    def test_no_verdict_no_check(self):
        bed = Bed()
        one = admission.check(bed.read(), None, bed.cfg())
        self.assertIn("verdict_missing", one.codes)
        self.assertFalse(one.approved)

    def test_a_head_that_moved_after_the_verdict_gets_no_check(self):
        bed = Bed()
        one = admission.check(bed.read(), record(head=fake.sha_of("another")),
                              bed.cfg())
        self.assertIn("verdict_stale", one.codes)

    def test_a_source_that_is_not_the_registered_branch_gets_no_check(self):
        bed = Bed()
        one = admission.check(bed.read(), record(), bed.cfg(
            registered_branch="integration/s1"))
        self.assertIn("source_not_registered", one.codes)

    def test_a_merge_result_on_another_tree_gets_no_check(self):
        bed = Bed()
        bed.host.trees[HEAD] = "tree-other"
        read = bed.read()
        one = admission.check(read, record(), bed.cfg())
        self.assertIn("tree_not_tested", one.codes)

    def test_the_next_sprint_s_unchanged_pr_keeps_its_check(self):
        # The previous admission made a merge commit whose tree is the tested
        # tree; the next sprints' PR sits on that tree, so it still passes.
        bed = Bed()
        merged_tree = TREE
        bed.host.shas.add("merge-of-sprint-1")
        bed.host.parents["merge-of-sprint-1"] = (BASE,)
        bed.host.trees["merge-of-sprint-1"] = merged_tree
        for path in suite.files_for(("suites",)):
            bed.host.blobs[("merge-of-sprint-1", path)] =                 bed.host.blobs[(BASE, path)]
        bed.host.refs["main"] = "merge-of-sprint-1"
        bed.host.prs[bed.number] = ifc.PrView(
            fake.REPO, bed.number, "integration/s2", HEAD, "main",
            "merge-of-sprint-1", "agent-bot", "open", True, HEAD, (), ())
        one = admission.check(bed.read(), record(tree=TREE), bed.cfg())
        self.assertTrue(one.approved, one.as_dict())

    def test_the_harness_never_merges_main(self):
        with self.assertRaises(refusal.BarRefused) as caught:
            admission.merge(Bed().host, 1, expected_head=HEAD,
                            expected_base=BASE, message="", intent_key="bvh:x")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertIn("never merges", str(caught.exception))

    def test_the_bar_s_checks_run_on_the_admission_too(self):
        bed = Bed()
        bed.host.runs = {"run-b": ifc.RunView(
            "run-b", HEAD, "success", jobs=("suites:skipped",),
            started_at="2026-12-24T11:00:00Z")}
        one = admission.check(bed.read(), record(), bed.cfg())
        self.assertIn("job_not_success", one.codes)


class TrainSeams(unittest.TestCase):
    def test_a_regeneration_inside_the_governor_is_refused(self):
        environ = {train_module.GOVERNOR_ENV: str(__import__("os").getpid())}
        stop = train_module.guard_regeneration(environ, derived=True)
        self.assertIsNotNone(stop)
        self.assertEqual(stop.code, "regenerated_in_governor")

    def test_a_regeneration_in_a_lane_is_allowed(self):
        self.assertIsNone(train_module.guard_regeneration({}, derived=True))
        self.assertIsNone(train_module.guard_regeneration(
            {train_module.GOVERNOR_ENV: "4242"}, derived=False))

    def test_a_run_inside_the_governor_does_not_start_a_batch(self):
        pages = []

        class Stub:
            base_ref = "integration/s2"

            def run(self, queue):
                raise AssertionError("the train must not be started")

        report = train_module.run(Stub(), (), environ={
            train_module.GOVERNOR_ENV: str(__import__("os").getpid())},
            derived=True, page=pages.append)
        self.assertIn("regenerated_in_governor", report["refused"])
        self.assertEqual(len(pages), 1)
        self.assertEqual(report["batches"], [])

    def test_the_queue_reaches_the_train_and_its_report_comes_back(self):
        seen = {}

        class Stub:
            base_ref = "integration/s2"

            def run(self, queue):
                seen["queue"] = tuple(queue())
                return {"batches": [{"landed": [7]}], "landed": [7],
                        "ejected": [], "pages": [], "refused": None}

        report = train_module.run(Stub(), ({"number": 7, "ref": "step/x"},))
        self.assertEqual(seen["queue"][0].number, 7)
        self.assertEqual(report["landed"], [7])

    def test_a_train_refusal_is_a_report_not_a_traceback(self):
        class Stub:
            base_ref = "integration/s2"

            def run(self, queue):
                raise train_module.merge_train_module.TrainRefused("no entry")

        report = train_module.run(Stub(), ())
        self.assertEqual(report["refused"], "no entry")

    def test_a_merge_outside_the_train_is_named_and_paged(self):
        pages = []
        merged = [{"number": 8}]
        prs = [type("Pr", (), {"number": 8, "state": "merged"}),
               type("Pr", (), {"number": 9, "state": "merged"}),
               type("Pr", (), {"number": 10, "state": "open"})]
        reasons = train_module.outside_train(
            {"batches": [{"landed": []}], "landed": [8]}, prs, page=pages.append)
        self.assertEqual([one.subject for one in reasons], ["9"])
        self.assertEqual(reasons[0].code, "outside_train_merge")
        self.assertEqual(len(pages), 1)

    def test_a_bad_queue_entry_is_one_typed_refusal(self):
        with self.assertRaises(refusal.BarRefused):
            train_module.queue_of([object()])


if __name__ == "__main__":
    unittest.main()
