#!/usr/bin/env python3
"""P2 (S5): the one verdict — every check, every failure its own reason.

The read is built by hand here so each check is decided alone: the twin of a red
case differs in one field. What the tests hold the bar to: it never passes an
input it did not get, one failure does not hide the others, and the rule it
applies is the one the repo states.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import sys
import unittest

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import interfaces as ifc  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import evidence  # noqa: E402
import inventory  # noqa: E402
import refusal  # noqa: E402

HEAD = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40
GOVERNOR = "gov-bot"
AGENT = "agent-bot"
OWNER = "owner-acct"


def stock(names=("suites", "registry")):
    return inventory.Inventory(
        tuple(inventory.Job(name) for name in names), "3.10", "base")


def green(**over):
    """A read that passes every check, and the cfg that says what the rule is."""
    pr = ifc.PrView("example/repo", 7, "topic", HEAD, "integration/s1", BASE,
                    AGENT, "open", True, MERGE, (GOVERNOR,), ())
    run = ifc.RunView("run-1", HEAD, "success",
                      jobs=("suites:success", "registry:success"),
                      started_at="2026-12-24T10:00:00Z")
    rule = evidence.RuleRead("integration/s1", ("CI",),
                             (ifc.SettingView("required_approvals", "present",
                                              "required: 1"),), "read")
    read = evidence.Read(pr, run, (run,), (evidence.Approval(GOVERNOR, HEAD),), rule,
                         (), ((HEAD, "tree-head"), (MERGE, "tree-head"),
                              (BASE, "tree-base")), (), "seed")
    cfg = {"inventory": stock(), "agent_accounts": (AGENT,),
           "owner_accounts": (OWNER,), "governor_accounts": (GOVERNOR,),
           "accounts_given": True, "contains": True,
           "texts": (), "diff_paths": (), "receipts": (),
           "check_authors": {}, "rulings": ()}
    for key, value in over.items():
        if key in ("pr", "run", "runs", "approvals", "rule", "comments",
                   "trees", "reasons"):
            read = read._replace(**{key: value})
        else:
            cfg[key] = value
    return read, cfg


class Pass(unittest.TestCase):
    def test_a_green_head_with_its_rule_met_is_approved(self):
        read, cfg = green()
        one = evaluator.evaluate(read, cfg)
        self.assertTrue(one.approved, one.text())
        self.assertEqual(one.necessity, "governor_required")
        self.assertEqual(one.checks,
                         ("open", "jobs", "rule", "contains", "tier", "receipts",
                          "text", "check"))

    def test_the_twin_that_differs_in_the_build_is_refused(self):
        read, cfg = green(run=ifc.RunView(
            "run-1", HEAD, "success", jobs=("suites:success",),
            started_at="2026-12-24T10:00:00Z"))
        one = evaluator.evaluate(read, cfg)
        self.assertFalse(one.approved)
        self.assertEqual(one.codes, ["job_missing"])


class Jobs(unittest.TestCase):
    def test_a_missing_job_is_not_green(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "success", jobs=("suites:success", "registry:skipped"),
            started_at="2026-12-24T10:00:00Z")))
        self.assertEqual(one.codes, ["job_not_success"])
        self.assertEqual(one.reasons[0].subject, "registry")

    def test_a_failed_run_is_not_green(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "failure", jobs=("suites:success", "registry:success"),
            started_at="2026-12-24T10:00:00Z")))
        self.assertEqual(one.codes, ["run_not_success"])

    def test_an_earlier_red_run_on_one_head_is_never_approved(self):
        red = ifc.RunView("r-old", HEAD, "failure", jobs=("suites:failure",),
                          started_at="2026-12-24T09:00:00Z")
        run = ifc.RunView("r-new", HEAD, "success",
                          jobs=("suites:success", "registry:success"),
                          started_at="2026-12-24T10:00:00Z")
        one = evaluator.evaluate(*green(run=run, runs=(red, run)))
        self.assertIn("run_earlier_red", one.codes)
        self.assertFalse(one.approved)

    def test_a_job_state_the_host_does_not_state_is_not_a_pass(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "success", jobs=("suites", "registry",),
            started_at="2026-12-24T10:00:00Z")))
        self.assertEqual(sorted(one.codes),
                         ["job_state_unknown", "job_state_unknown"])
        self.assertFalse(one.approved)

    def test_a_matrix_states_one_job_twice_and_both_must_be_green(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "success",
            jobs=("suites:success", "suites:skipped", "registry:success"),
            started_at="2026-12-24T10:00:00Z")))
        self.assertEqual(one.codes, ["job_not_success"])

    def test_a_job_named_with_a_colon_keeps_its_name(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "success",
            jobs=("suites:success", "registry:success", "build: linux:success"),
            started_at="2026-12-24T10:00:00Z")))
        self.assertTrue(one.approved, one.text())

    def test_the_states_compare_without_case(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "success", jobs=("suites:SUCCESS", "registry:Success"),
            started_at="2026-12-24T10:00:00Z")))
        self.assertTrue(one.approved, one.text())

    def test_a_pending_run_is_neither_green_nor_red(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "pending", jobs=("suites:success", "registry:success"),
            started_at="2026-12-24T10:00:00Z")))
        self.assertEqual(one.codes, ["run_not_success"])
        self.assertFalse(one.approved)

    def test_a_pending_job_is_neither_green_nor_red(self):
        one = evaluator.evaluate(*green(run=ifc.RunView(
            "r", HEAD, "success", jobs=("suites:success", "registry:pending"),
            started_at="2026-12-24T10:00:00Z")))
        self.assertEqual(one.codes, ["job_not_success"])

    def test_an_unknown_setting_is_not_an_absent_rule(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "unknown", None),), "read")
        one = evaluator.evaluate(*green(rule=rule))
        self.assertEqual(one.codes, ["rule_unread"])
        self.assertEqual(one.necessity, "unknown")

    def test_no_run_at_all_is_named(self):
        one = evaluator.evaluate(*green(run=None, runs=()))
        self.assertIn("run_missing", one.codes)
        self.assertFalse(one.approved)


class Rule(unittest.TestCase):
    def test_the_rule_is_read_not_assumed(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "absent", None),), "read")
        one = evaluator.evaluate(*green(rule=rule))
        self.assertEqual(one.codes, ["rule_unread"])
        self.assertEqual(one.necessity, "unknown")

    def test_a_rule_of_no_effect_is_a_count_of_zero(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "absent", "0"),), "read")
        one = evaluator.evaluate(*green(rule=rule, approvals=()))
        self.assertTrue(one.approved, one.text())
        self.assertEqual(one.necessity, "met_without")

    def test_an_unreadable_rule_is_named(self):
        rule = evidence.RuleRead("integration/s1", (), (), "unknown")
        one = evaluator.evaluate(*green(rule=rule))
        self.assertIn("rule_unread", one.codes)

    def test_an_owner_override_is_recorded_not_failed(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "present", "required: 1"),),
            "read")
        one = evaluator.evaluate(*green(rule=rule, approvals=(
            evidence.Approval(OWNER, HEAD),)))
        self.assertTrue(one.approved, one.text())
        self.assertEqual(one.necessity, "owner_override")

    def test_a_rule_met_without_the_governor_is_named(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "present", "required: 1"),),
            "read")
        one = evaluator.evaluate(*green(rule=rule, approvals=(
            evidence.Approval("someone-else", HEAD),)))
        self.assertEqual(one.necessity, "met_without")

    def test_who_authored_the_pr_does_not_change_the_count(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "present", "required: 1"),),
            "read")
        agent_pr, cfg = green(rule=rule, approvals=(evidence.Approval(AGENT, HEAD),))
        owner_pr, _cfg = green(rule=rule, approvals=(evidence.Approval(AGENT, HEAD),))
        import dataclasses
        owner_pr = owner_pr._replace(
            pr=dataclasses.replace(owner_pr.pr, author_id=OWNER))
        one = evaluator.evaluate(agent_pr, cfg)
        two = evaluator.evaluate(owner_pr, cfg)
        self.assertEqual(one.codes, two.codes,
                         "an author's own approval is read the same either way")

    def test_an_agent_approval_is_not_counted_and_is_named(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "present", "required: 1"),),
            "read")
        one = evaluator.evaluate(*green(rule=rule, approvals=(
            evidence.Approval(AGENT, HEAD),)))
        self.assertEqual(one.codes, [])
        self.assertIn("approval_agent", [note.code for note in one.notes])

    def test_two_needed_and_none_given_is_short_even_with_the_governor(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "present", "required: 2"),),
            "read")
        one = evaluator.evaluate(*green(rule=rule, approvals=()))
        self.assertEqual(one.codes, ["approval_missing"])
        self.assertEqual(one.necessity, "unknown")

    def test_two_needed_and_one_given_is_met_by_the_governor(self):
        rule = evidence.RuleRead("integration/s1", (), (
            ifc.SettingView("required_approvals", "present", "required: 2"),),
            "read")
        one = evaluator.evaluate(*green(rule=rule, approvals=(
            evidence.Approval(OWNER, HEAD),)))
        self.assertTrue(one.approved, one.text())
        self.assertEqual(one.necessity, "governor_required")


class Trees(unittest.TestCase):
    def test_a_moved_base_is_named(self):
        one = evaluator.evaluate(*green(contains=False))
        self.assertEqual(one.codes, ["base_moved"])

    def test_the_admission_tree_test_passes_on_the_tested_tree(self):
        one = evaluator.evaluate(*green(expect_contains=True,
                                       tested_tree="tree-head"))
        self.assertTrue(one.approved, one.text())

    def test_an_untested_merge_tree_is_refused(self):
        read, cfg = green(expect_contains=True, tested_tree="tree-head")
        read = read._replace(trees=((HEAD, "tree-head"), (MERGE, "tree-other")))
        one = evaluator.evaluate(read, cfg)
        self.assertEqual(one.codes, ["tree_not_tested"])

    def test_a_missing_tested_tree_is_a_refusal(self):
        read, cfg = green()
        cfg.pop("tested_tree", None)
        cfg["expect_contains"] = True
        one = evaluator.evaluate(read, cfg)
        self.assertEqual(one.codes, ["tree_unread"])


class Tier(unittest.TestCase):
    def test_a_t3_path_without_a_ruling_refuses(self):
        one = evaluator.evaluate(*green(diff_paths=("core/paths.py",)))
        self.assertEqual(one.codes, ["paths_unruled"])
        self.assertEqual(one.reasons[0].subject, "core/paths.py")

    def test_an_owner_ruling_naming_the_path_passes_it(self):
        import ledger
        text = "the ruling: core/paths.py is governed"
        one = evaluator.evaluate(*green(
            diff_paths=("core/paths.py",),
            rulings=({"id": "R-1", "text": text, "text_hash":
                      ledger.text_hash(text), "kind": "directive", "author_kind": "owner",
                      "verbatim": True},)))
        self.assertTrue(one.approved, one.text())

    def test_an_under_declared_tier_is_named(self):
        import ledger
        text = "the ruling: .github/** is governed"
        one = evaluator.evaluate(*green(
            diff_paths=(".github/workflows/ci.yml",), declared_tier="T1",
            rulings=({"id": "R-2", "text": text,
                      "text_hash": ledger.text_hash(text),
                      "kind": "directive", "author_kind": "owner", "verbatim": True},)))
        self.assertIn("tier_unruled", one.codes)

    def test_a_pipeline_edit_is_named(self):
        one = evaluator.evaluate(*green(pipeline_edit="scripts/scope_gate.sh"))
        self.assertEqual(one.codes, ["pipeline_edit"])


class Text(unittest.TestCase):
    def test_each_marker_has_its_own_reason(self):
        one = evaluator.evaluate(*green(texts=(
            ("head message", "a fix [skip ci]"),
            ("PR body", "closes nothing; #done"),
            ("commit trailer", "fixes #12"),)))
        self.assertEqual(sorted(one.codes),
                         ["done_marker", "skip_ci", "smart_commit"])

    def test_a_comment_never_acts(self):
        one = evaluator.evaluate(*green(comments=(
            ifc.Comment("91", OWNER, "2026-12-24T09:00:00Z",
                        "[skip ci] fixes #12 #done"),)))
        self.assertEqual(one.codes, [],
                         "a commenter's words are not the head's own texts")


class Forged(unittest.TestCase):
    def test_a_check_from_another_app_does_not_count(self):
        one = evaluator.evaluate(*green(check_authors={"governor-bar": "impostor"}))
        self.assertEqual(one.codes, ["forged_status"])

    def test_the_governor_s_own_check_is_not_forged(self):
        one = evaluator.evaluate(*green(check_authors={"governor-bar": GOVERNOR}))
        self.assertTrue(one.approved, one.text())


class Many(unittest.TestCase):
    def test_one_failure_does_not_hide_the_others(self):
        one = evaluator.evaluate(*green(
            run=ifc.RunView("r", HEAD, "failure", jobs=("suites:failure",),
                            started_at="2026-12-24T10:00:00Z"),
            contains=False,
            diff_paths=("core/paths.py",),
            texts=(("head", "[skip ci]"),)))
        self.assertEqual(sorted(one.codes),
                         ["base_moved", "job_missing", "job_not_success",
                          "paths_unruled", "run_not_success", "skip_ci"])

    def test_the_reads_own_reasons_are_carried(self):
        reasons = (refusal.make("run_other_head", "run-9", "names another sha"),)
        one = evaluator.evaluate(*green(reasons=reasons))
        self.assertIn("run_other_head", one.codes)
        self.assertFalse(one.approved)

    def test_a_merged_pr_has_nothing_to_approve(self):
        read, cfg = green()
        merged = ifc.PrView("example/repo", 7, "topic", HEAD, "integration/s1",
                            BASE, AGENT, "merged", True, MERGE, (GOVERNOR,), ())
        read = read._replace(pr=merged)
        one = evaluator.evaluate(read, cfg)
        self.assertIn("pr_not_open", one.codes)

    def test_an_inventory_problem_is_carried_and_the_jobs_still_checked(self):
        broken = inventory.parse(
            '{"schema": "bvh.ab.manifest/1", "workflows": ["suites", "registry"]}',
            '{"schema": "bvh.prepush/1", "python": "3.10", "jobs": '
            '[{"job": "registry", "name": "registry", "cost_s": "ten"}]}')
        one = evaluator.evaluate(*green(inventory=broken))
        self.assertIn("inventory_item", one.codes)
        self.assertNotIn("job_missing", one.codes)

    def test_an_empty_inventory_refuses(self):
        empty = inventory.Inventory((), "3.10", "base")
        one = evaluator.evaluate(*green(inventory=empty))
        self.assertIn("inventory_empty", one.codes)

    def test_a_receipt_problem_is_named(self):
        one = evaluator.evaluate(*green(
            receipts=lambda pr: [refusal.make("receipt_missing", "tree", "absent")]))
        self.assertEqual(one.codes, ["receipt_missing"])

    def test_no_read_is_one_typed_refusal(self):
        one = evaluator.evaluate(None)
        self.assertEqual(one.codes, ["adapter_unknown"])


if __name__ == "__main__":
    unittest.main()
