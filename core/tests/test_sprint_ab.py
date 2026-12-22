#!/usr/bin/env python3
"""The sprint A/B compare (plan 4.3 S11-inc, R13/R14; AB-1).

One test per verdict rule of the step row, of the 5/5.1 rows naming AB-1, and of
the round-2 review's reproductions: a record is validated first (closed lists,
required facts, no contradictions) and only then judged. Every case here was red
on the round-1 head.

`REPO` is a throwaway git repository built in `setUpClass`, so the brief's change
list is a real `git diff base..head`.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import sprint_ab  # noqa: E402
import state_schema as schema  # noqa: E402
from sqlite_doubles import SqliteLedger  # noqa: E402


class Bench(SqliteLedger):
    """The contract suite's ledger bench, bound to the store under test."""

    def __init__(self, conn):
        self._conn = conn


TREE_A = "a" * 40
TREE_B = "b" * 40
HEAD = "c" * 40
MERGE = "d" * 40
BASE_COMMIT = "e" * 40

REPO = None
SHA_BASE = None
SHA_HEAD = None


def setUpModule():
    """A two-commit repository for the diff leg (a fixture, not a worktree)."""
    global REPO, SHA_BASE, SHA_HEAD
    REPO = tempfile.mkdtemp(prefix="s11-ab-repo-")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    for command in (["git", "init", "-q", "."],
                    ["git", "config", "user.email", "t@e"],
                    ["git", "config", "user.name", "t"]):
        subprocess.run(command, cwd=REPO, check=True, env=env)
    Path(REPO, "core", "tests").mkdir(parents=True)
    Path(REPO, "core", "tests", "test_one.py").write_text(
        "def test_one():\n    assert True\n", encoding="utf-8")
    Path(REPO, "README.md").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=REPO, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=REPO, check=True, env=env)
    SHA_BASE = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, check=True,
                              capture_output=True, text=True, env=env).stdout.strip()
    Path(REPO, "core", "tests", "test_one.py").write_text(
        "def test_one():\n    assert True\ndef test_two():\n    assert True\n",
        encoding="utf-8")
    Path(REPO, "core", "tests", "test_three.py").write_text(
        "def test_three():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=REPO, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "head"], cwd=REPO, check=True, env=env)
    SHA_HEAD = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, check=True,
                              capture_output=True, text=True, env=env).stdout.strip()


def tearDownModule():
    shutil.rmtree(REPO, ignore_errors=True)


def _tests(**overrides):
    base = {
        "t/x.py::X.a": {"result": "pass", "file_sha": "1" * 8},
        "t/x.py::X.b": {"result": "pass", "file_sha": "1" * 8},
        "t/y.py::Y.a": {"result": "pass", "file_sha": "2" * 8},
    }
    base.update(overrides)
    return base


def _planted(path="out/score.json", base="f" * 64, planted="e" * 64):
    return {path: {"base": base, "planted": planted, "observed": planted}}


def run(run_id, tree, **overrides):
    data = {"run_id": run_id, "tree_sha": tree, "status": "complete",
            "tests": _tests(), "paths": {"out/score.json": "f" * 64},
            "planted": _planted()}
    data.update(overrides)
    return data


def record(**overrides):
    """A comparable sprint: A on main's tree, a clean repeat, B equal to A."""
    data = {
        "schema_version": 1,
        "sprint": "s1",
        "repo": {"path": REPO, "base_ref": SHA_BASE, "head_ref": SHA_HEAD},
        "admission": {"main_tree_sha": TREE_A},
        "derived": {"docs/baseline/baseline.json": "9" * 64},
        "reference": run("A-1", TREE_A),
        "repeat": run("A-2", TREE_A),
        "candidate": run("B-1", TREE_B, frozen_head=HEAD),
        "attempts": [{"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
                      "status": "complete", "conclusion": "green"}],
        "prs": [{"number": 149, "head_sha": HEAD, "merge_sha": MERGE,
                 "declared": {"tests_added": [], "tests_changed": [],
                              "tests_removed": [], "outputs": []}}],
        "commits": [HEAD, MERGE],
        "pinned_check": {"conclusion": "success", "changed": [], "deleted": [],
                         "summary": "no change"},
        "host_runs": [{"run_id": "R-1", "sha": HEAD, "conclusion": "success"}],
        "shared_state": {"restore": {"ok": True}},
        "history": {"last_runs_ended_well": True},
    }
    data.update(overrides)
    return data


class Verdicts(unittest.TestCase):
    def compare(self, data=None, waivers=None):
        return sprint_ab.compare(data or record(), waivers=waivers)

    def and_declared_add(self, data):
        data["candidate"]["tests"]["t/n.py::N.a"] = {"result": "pass",
                                                     "file_sha": "3" * 8}
        data["prs"][0]["declared"]["tests_added"] = ["t/n.py::N.a"]
        return data

    def test_a_comparable_sprint_with_no_change_is_no_output_change(self):
        result = self.compare()
        self.assertEqual(result.verdict, "NO OUTPUT CHANGE", result.reason)
        self.assertEqual(result.items, {})

    # --- B1: results, not only presence ---------------------------------

    def test_a_failing_result_in_b_is_a_regression(self):
        """A pass in A, a fail in B, the same file: a fail is a regression."""
        data = self.and_declared_add(record())
        data["candidate"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "b_test_not_green")
        self.assertIn("t/y.py::Y.a", result.undeclared)
        self.assertIn("t/y.py::Y.a", result.brief())

    def test_a_skipped_or_errored_or_null_result_in_b_is_a_regression(self):
        for value in ("skipped", "error", None):
            with self.subTest(result=value):
                data = self.and_declared_add(record())
                data["candidate"]["tests"]["t/y.py::Y.a"]["result"] = value
                result = self.compare(data)
                self.assertEqual(result.verdict, "FAIL", result.reason)
                self.assertEqual(result.reason, "b_test_not_green")

    def test_a_declared_added_test_must_pass_in_b(self):
        data = record()
        data["candidate"]["tests"]["t/n.py::N.a"] = {"result": "fail",
                                                     "file_sha": "3" * 8}
        data["prs"][0]["declared"]["tests_added"] = ["t/n.py::N.a"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "b_test_not_green")

    def test_a_declared_changed_test_that_skips_in_b_is_a_regression(self):
        data = record()
        data["candidate"]["tests"]["t/y.py::Y.a"] = {"result": "skipped",
                                                     "file_sha": "9" * 8}
        data["prs"][0]["declared"]["tests_changed"] = ["t/y.py::Y.a"]
        data["pinned_check"]["changed"] = ["t/y.py"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "b_test_not_green")

    def test_a_waiver_never_covers_a_failing_test_in_b(self):
        data = record()
        data["repeat"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        data["candidate"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        result = self.compare(data, waivers={"t/y.py::Y.a": "C-U1"})
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "b_test_not_green")

    def test_a_waiver_never_covers_a_dropped_test(self):
        data = self.and_declared_add(record())
        data["candidate"]["tests"].pop("t/y.py::Y.a")
        data["pinned_check"]["deleted"] = ["t/y.py"]
        result = self.compare(data, waivers={"t/y.py::Y.a": "C-U1"})
        self.assertEqual(result.verdict, "FAIL", result.reason)
        self.assertEqual(result.reason, "undeclared_drop")
        self.assertIn("t/y.py::Y.a", result.undeclared)

    # --- B2: missing evidence ------------------------------------------

    def test_missing_or_contradictory_evidence_gives_no_verdict(self):
        cases = {
            "commits empty": lambda d: d.update(commits=[]),
            "commits absent": lambda d: d.pop("commits"),
            "commits omit the head": lambda d: d.update(commits=[MERGE]),
            "zero tests": lambda d: [d[name].update(tests={}) for name in
                                     ("reference", "repeat", "candidate")],
            "tests absent": lambda d: [d[name].pop("tests") for name in
                                       ("reference", "repeat", "candidate")],
            "file_sha absent": lambda d: [test.pop("file_sha") for name in
                                          ("reference", "repeat", "candidate")
                                          for test in d[name]["tests"].values()],
            "tree shas absent": lambda d: (d["admission"].pop("main_tree_sha"),
                                           d["reference"].pop("tree_sha")),
            "repeat reuses A's run id": lambda d: d["repeat"].update(run_id="A-1"),
            "repeat on another tree": lambda d: d["repeat"].update(tree_sha="7" * 40),
            "runs incomplete": lambda d: [d[name].update(status="incomplete") for name
                                          in ("reference", "repeat", "candidate")],
            "red A": lambda d: d["reference"]["tests"]["t/y.py::Y.a"].update(
                result="fail"),
            "candidate not among attempts": lambda d: d["candidate"].update(
                run_id="B-7"),
            "counted attempt elsewhere": lambda d: d.update(attempts=[
                {"run_id": "B-1", "head": "9" * 40, "tree_sha": "8" * 40,
                 "status": "complete", "conclusion": "green"}]),
            "host runs empty": lambda d: d.update(host_runs=[]),
            "host runs absent": lambda d: d.pop("host_runs"),
            "pinned empty": lambda d: d.update(pinned_check={}),
            "pinned summary contradicts": lambda d: d["pinned_check"].update(
                summary="FAIL: 3 failed", conclusion="success"),
            "no PRs and no commits": lambda d: d.update(prs=[], commits=[]),
            "attempt status typo": lambda d: d["attempts"][0].update(status="failed"),
            "attempt conclusion typo": lambda d: d["attempts"][0].update(
                conclusion="ok"),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                data = record()
                mutate(data)
                result = self.compare(data)
                self.assertIsNone(result.verdict,
                                  f"{name}: {result.verdict} / {result.reason}")
                self.assertTrue(result.problems, name)

    def test_a_stale_a_gives_no_verdict(self):
        data = record()
        data["admission"]["main_tree_sha"] = "e" * 40
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "stale_a")

    def test_a_commit_without_a_step_pr_gives_no_verdict(self):
        data = record()
        data["commits"].append("9" * 40)
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "unattributed_commit")
        self.assertIn("9" * 40, " ".join(result.problems))

    def test_a_failed_restore_stops_b(self):
        data = record()
        data["shared_state"]["restore"] = {"ok": False, "detail": "drift"}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "restore_failed")
        self.assertIn("drift", " ".join(result.problems))

    def test_a_run_without_a_manifest_is_not_reportable(self):
        data = record()
        data["reference"]["paths"] = {}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertTrue(any("paths is empty" in problem
                            for problem in result.problems), result.problems)

    def test_a_host_run_failure_on_the_frozen_head_is_a_fail(self):
        data = record()
        data["host_runs"][0]["conclusion"] = "failure"
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "pinned_disagreement")

    def test_a_pinned_check_that_failed_is_a_fail(self):
        data = record()
        data["pinned_check"].update(conclusion="failure",
                                    summary="FAIL: 3 failed")
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "pinned_check_failed")

    def test_a_history_that_is_unknown_is_a_problem(self):
        data = record()
        data["history"] = {"last_runs_ended_well": None}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertTrue(any("boolean" in problem for problem in result.problems))

    # --- B3: flips and attempts -----------------------------------------

    def test_green_then_red_on_one_tree_is_a_flip(self):
        data = record()
        data["attempts"].append({"run_id": "B-2", "head": HEAD,
                                 "tree_sha": TREE_B, "status": "complete",
                                 "conclusion": "failed"})
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "same_tree_flip")
        self.assertTrue(result.quarantined)

    def test_a_green_b_after_a_failed_b_on_one_head_is_a_flip(self):
        data = record()
        data["attempts"] = [
            {"run_id": "B-0", "head": HEAD, "tree_sha": TREE_B,
             "status": "complete", "conclusion": "failed"},
            {"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
             "status": "complete", "conclusion": "green"},
        ]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "same_tree_flip")
        self.assertTrue(result.quarantined)

    def test_only_failed_attempts_is_a_failed_b(self):
        data = record()
        data["attempts"] = [{"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
                             "status": "complete", "conclusion": "failed"}]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "b_failed")

    def test_a_lost_runner_then_a_green_attempt_is_not_a_verdict_yet(self):
        """The plan allows up to three lost attempts; the complete one counts."""
        data = record()
        data["attempts"] = [{"run_id": "B-0", "head": HEAD, "tree_sha": TREE_B,
                             "status": "incomplete", "conclusion": "green"},
                            {"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
                             "status": "complete", "conclusion": "green"}]
        result = self.compare(data)
        self.assertEqual(result.verdict, "NO OUTPUT CHANGE", result.reason)
        self.assertEqual(result.attempts[0]["status"], "incomplete")

    def test_only_lost_attempts_gives_incomplete(self):
        data = record()
        data["attempts"] = [{"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
                             "status": "incomplete", "conclusion": "green"}]
        data["candidate"]["run_id"] = "B-1"
        result = self.compare(data)
        self.assertEqual(result.verdict, "INCOMPLETE")
        self.assertEqual(result.reason, "runner_lost")

    def test_more_lost_attempts_than_the_plan_allows_gives_no_verdict(self):
        data = record()
        data["attempts"] = [{"run_id": "I%d" % n, "head": HEAD,
                             "tree_sha": TREE_B, "status": "incomplete",
                             "conclusion": "green"} for n in range(4)]
        data["attempts"].append({"run_id": "B-1", "head": HEAD,
                                 "tree_sha": TREE_B, "status": "complete",
                                 "conclusion": "green"})
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "attempts_exhausted")

    # --- B4: the planted difference is computed -------------------------

    def test_a_planted_flag_is_not_a_finding(self):
        data = record()
        data["reference"]["planted"] = {"out/score.json": "missed"}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertTrue(any("planted" in problem for problem in result.problems))

    def test_a_planted_difference_missed_in_one_path_is_not_measured(self):
        data = record()
        data["reference"]["paths"]["out/other.json"] = "0" * 64
        data["candidate"]["paths"]["out/other.json"] = "0" * 64
        data["repeat"]["paths"]["out/other.json"] = "0" * 64
        data["reference"]["planted"]["out/other.json"] = {
            "base": "0" * 64, "planted": "1" * 64, "observed": "0" * 64}
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.reason, "planted_not_tried")
        self.assertIn("out/other.json", result.brief())

    def test_a_planted_difference_that_does_not_change_the_output_is_not_tried(self):
        data = record()
        data["reference"]["planted"]["out/score.json"] = {
            "base": "f" * 64, "planted": "f" * 64, "observed": "f" * 64}
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.reason, "planted_not_tried")

    def test_a_regeneration_must_reproduce_the_declared_derived_content(self):
        data = record()
        data["regenerations"] = [
            {"sha": "8" * 40, "parent_sha": "7" * 40,
             "paths": {"docs/baseline/baseline.json": "9" * 64}}]
        data["commits"].append("8" * 40)
        self.assertEqual(self.compare(data).verdict, "NO OUTPUT CHANGE")
        data["regenerations"][0]["paths"] = {"docs/baseline/baseline.json":
                                            "6" * 64}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "unattributed_commit")

    def test_a_regeneration_commit_touching_another_file_gives_no_verdict(self):
        data = record()
        data["regenerations"] = [{"sha": "8" * 40, "parent_sha": "7" * 40,
                                  "paths": {"core/state_schema.py": "9" * 64}}]
        data["commits"].append("8" * 40)
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "unattributed_commit")

    def test_batch_merges_need_their_record(self):
        data = record()
        data["commits"].append("5" * 40)
        data["batch"] = {"merges": [{"merge_sha": "5" * 40}]}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "unattributed_commit")
        data["batch"] = {"merges": [{"merge_sha": "5" * 40,
                                     "composed_head": "5" * 40, "prs": [149]}]}
        self.assertEqual(self.compare(data).verdict, "NO OUTPUT CHANGE")

    # --- the two directions ---------------------------------------------

    def test_an_undeclared_dropped_test_fails(self):
        data = record()
        data["candidate"]["tests"].pop("t/x.py::X.b")
        data["pinned_check"]["changed"] = ["t/x.py"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "undeclared_drop")

    def test_a_renamed_test_is_a_drop_and_an_addition(self):
        data = record()
        data["candidate"]["tests"]["t/x.py::X.b2"] = {"result": "pass",
                                                      "file_sha": "1" * 8}
        data["candidate"]["tests"].pop("t/x.py::X.b")
        data["pinned_check"]["changed"] = ["t/x.py"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertIn("undeclared", result.reason)

    def test_an_undeclared_changed_test_file_fails(self):
        data = record()
        data["candidate"]["tests"]["t/y.py::Y.a"]["file_sha"] = "9" * 8
        data["pinned_check"]["changed"] = ["t/y.py"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "undeclared_change")

    def test_a_declared_change_is_listed_by_name(self):
        data = record()
        data["candidate"]["tests"]["t/y.py::Y.a"]["file_sha"] = "9" * 8
        data["prs"][0]["declared"]["tests_changed"] = ["t/y.py::Y.a"]
        data["pinned_check"]["changed"] = ["t/y.py"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "PASS", result.reason)
        self.assertIn("t/y.py::Y.a", result.brief())
        self.assertEqual(result.declared[0]["name"], "t/y.py::Y.a")

    def test_a_declared_change_absent_from_b_fails(self):
        data = record()
        data["prs"][0]["declared"]["tests_added"] = ["t/g.py::G.new"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "declared_change_missing")
        self.assertIn("t/g.py::G.new", " ".join(result.missing_declared))

    def test_a_declared_removal_absent_from_a_fails(self):
        data = record()
        data["prs"][0]["declared"]["tests_removed"] = ["t/none.py::N.gone"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "declared_change_missing")

    def test_a_declared_test_removal_that_is_present_in_b_fails(self):
        data = record()
        data["prs"][0]["declared"]["tests_removed"] = ["t/x.py::X.b"]
        data["candidate"]["tests"].pop("t/x.py::X.b")
        data["pinned_check"]["changed"] = ["t/x.py"]
        result = self.compare(data)
        self.assertIn("t/x.py::X.b", " ".join(result.listed_by_name()))

    def test_a_correctly_declared_new_output_is_not_a_fail(self):
        data = record()
        data["candidate"]["paths"]["out/new.json"] = "1" * 64
        data["reference"]["planted"]["out/new.json"] = {
            "base": None, "planted": "1" * 64, "observed": "1" * 64}
        data["prs"][0]["declared"]["outputs"] = ["out/new.json"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "PASS", result.reason)

    def test_an_output_that_changed_undeclared_fails(self):
        data = record()
        data["candidate"]["paths"]["out/score.json"] = "3" * 64
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "undeclared_change")

    def test_a_declared_output_change_present_in_b_names_it(self):
        data = record()
        data["candidate"]["paths"]["out/score.json"] = "3" * 64
        data["prs"][0]["declared"]["outputs"] = ["out/score.json"]
        self.assertEqual(self.compare(data).verdict, "PASS")

    # --- the noise floor and waivers ------------------------------------

    def test_a_noisy_test_is_not_measured_not_dropped(self):
        data = record()
        data["repeat"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.reason, "noise_floor")
        self.assertEqual(result.items["t/y.py::Y.a"], "not_measured")

    def test_a_waiver_lets_a_noisy_item_through_and_names_it(self):
        data = record()
        data["repeat"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        result = self.compare(data, waivers={"t/y.py::Y.a": "C-U0001"})
        self.assertEqual(result.verdict, "NO OUTPUT CHANGE", result.reason)
        self.assertIn("waived", result.brief().lower())
        self.assertEqual(result.waived, {"t/y.py::Y.a": "C-U0001"})

    def test_a_waiver_needs_a_known_item_and_a_source(self):
        data = record()
        data["repeat"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        for waivers in ({"nonexistent": "C-U1"}, {"t/y.py::Y.a": ""}, {}):
            with self.subTest(waivers=waivers):
                result = self.compare(data, waivers=waivers or None)
                if waivers == {}:
                    self.assertEqual(result.verdict, "NOT_MEASURED")
                else:
                    self.assertIsNone(result.verdict)
                    self.assertEqual(result.reason, "invalid_waiver")

    def test_an_undeclared_added_test_fails(self):
        data = record()
        data["candidate"]["tests"]["t/z.py::Z.a"] = {"result": "pass",
                                                     "file_sha": "4" * 8}
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "undeclared_change")
        self.assertIn("t/z.py::Z.a", result.undeclared)

    def test_a_path_only_in_the_repeat_is_not_measured(self):
        data = record()
        data["repeat"]["paths"]["out/only.json"] = "7" * 64
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.items["out/only.json"], "not_measured")

    def test_a_test_only_in_the_repeat_is_not_measured(self):
        data = record()
        data["repeat"]["tests"]["t/z.py::Z.a"] = {"result": "pass",
                                                  "file_sha": "4" * 8}
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.items["t/z.py::Z.a"], "not_measured")

    # --- R17 and R14 ----------------------------------------------------

    def test_the_pinned_check_and_the_host_runs_sit_beside_the_verdict(self):
        data = record()
        data["candidate"]["tests"]["t/y.py::Y.a"]["file_sha"] = "9" * 8
        data["prs"][0]["declared"]["tests_changed"] = ["t/y.py::Y.a"]
        data["pinned_check"].update(changed=["t/y.py"],
                                    summary="1 changed test file")
        result = self.compare(data)
        self.assertEqual(result.verdict, "PASS", result.reason)
        brief = result.brief()
        self.assertIn("1 changed test file", brief)
        self.assertIn("R-1", brief)

    def test_a_disagreement_between_the_records_is_a_fail(self):
        data = record()
        data["pinned_check"]["changed"] = ["t/y.py"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "pinned_disagreement")

    def test_the_brief_lists_the_change_from_git_diff(self):
        result = self.compare()
        self.assertEqual(result.verdict, "NO OUTPUT CHANGE", result.reason)
        brief = result.brief()
        self.assertIn("core/tests/test_one.py", brief)
        self.assertIn("core/tests/test_three.py", brief)

    def test_a_record_without_the_diff_leg_is_not_measured(self):
        data = record()
        data.pop("repo")
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.reason, "diff_missing")

    def test_a_broken_diff_is_a_named_refusal(self):
        data = record()
        data["repo"]["base_ref"] = "0" * 40
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "diff_unreadable")

    def test_the_record_names_the_tree_the_head_the_prs_and_every_attempt(self):
        data = record()
        data["attempts"].append({"run_id": "B-0", "head": HEAD,
                                 "tree_sha": TREE_B, "status": "incomplete",
                                 "conclusion": "green"})
        result = self.compare(data)
        brief = result.brief()
        for needle in (TREE_A, HEAD, "#149", "B-1", "B-0"):
            self.assertIn(needle, brief)
        self.assertEqual(len(result.attempts), 2)

    def test_last_runs_that_never_ended_well_are_named(self):
        data = record()
        data["history"] = {"last_runs_ended_well": False,
                           "detail": "the last three runs ended red"}
        result = self.compare(data)
        self.assertIn("last three runs ended red", result.brief())
        self.assertEqual(sprint_ab.preflight(data)[0]["code"], "last_runs_not_good")


class Recording(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-ab-"))
        self.conn = schema.open_control(self.tmp / "control.db", create=True)
        contract_suite.seed(self.conn)
        self.ledger = Bench(self.conn)

    def tearDown(self):
        try:
            self.conn.close()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_verdict_is_recorded_in_the_frozen_tables_and_the_ledger(self):
        result = sprint_ab.compare(record())
        written = sprint_ab.write(self.conn, self.ledger, result, at="2026-12-22T00:00:00")
        self.assertEqual(written, "AB-s1-1")
        run = self.conn.execute("SELECT arm, tree_sha FROM ab_runs WHERE id='A-1'"
                                ).fetchone()
        self.assertEqual((run["arm"], run["tree_sha"]), ("A", TREE_A))
        row = self.conn.execute("SELECT * FROM ab_verdicts WHERE id=?", (written,)
                                ).fetchone()
        self.assertEqual(row["verdict"], "NO OUTPUT CHANGE")
        self.assertEqual(row["a_repeat_run"], "A-2")
        events = self.ledger.events("ab_verdict", written)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"],
                         "no_output_change_or_none_declared")

    def test_every_attempt_goes_into_ab_runs_the_failed_one_included(self):
        data = record()
        data["attempts"] = [
            {"run_id": "B-0", "head": HEAD, "tree_sha": TREE_B,
             "status": "complete", "conclusion": "failed"},
            {"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
             "status": "complete", "conclusion": "failed"},
        ]
        result = sprint_ab.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        sprint_ab.write(self.conn, self.ledger, result, at="t")
        rows = {row["id"]: row["status"] for row in self.conn.execute(
            "SELECT id, status FROM ab_runs").fetchall()}
        self.assertEqual(rows["B-0"], "failed")
        self.assertEqual(rows["B-1"], "failed")

    def test_a_recorded_verdict_is_not_rewritten_by_this_store(self):
        result = sprint_ab.compare(record())
        sprint_ab.write(self.conn, self.ledger, result, at="t1")
        with self.assertRaises(sprint_ab.AbRefused) as ctx:
            sprint_ab.write(self.conn, self.ledger, result, at="t2")
        self.assertEqual(ctx.exception.code, "already_recorded")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ab_verdicts"
                                           ).fetchone()[0], 1)

    def test_new_run_ids_on_one_tree_do_not_store_a_second_verdict(self):
        """A FAIL on a tree stands; new run ids on that tree are a flip."""
        data = record()
        data["attempts"][0]["conclusion"] = "failed"
        first = sprint_ab.compare(data)
        self.assertEqual(first.verdict, "FAIL")
        sprint_ab.write(self.conn, self.ledger, first, at="t1")
        second_data = record()
        second_data["reference"]["run_id"] = "A-3"
        second_data["repeat"]["run_id"] = "A-4"
        second_data["candidate"]["run_id"] = "B-9"
        second_data["attempts"] = [{"run_id": "B-9", "head": HEAD,
                                   "tree_sha": TREE_B, "status": "complete",
                                   "conclusion": "green"}]
        second = sprint_ab.compare(second_data)
        self.assertEqual(second.verdict, "NO OUTPUT CHANGE")
        with self.assertRaises(sprint_ab.AbRefused) as ctx:
            sprint_ab.write(self.conn, self.ledger, second, at="t2")
        self.assertEqual(ctx.exception.code, "already_recorded")

    def test_a_second_verdict_reusing_run_a_is_refused(self):
        sprint_ab.write(self.conn, self.ledger, sprint_ab.compare(record()), at="t1")
        data = record()
        data["candidate"]["run_id"] = "B-2"
        data["candidate"]["tree_sha"] = "6" * 40
        data["attempts"] = [{"run_id": "B-2", "head": HEAD, "tree_sha": "6" * 40,
                             "status": "complete", "conclusion": "green"}]
        with self.assertRaises(sprint_ab.AbRefused) as ctx:
            sprint_ab.write(self.conn, self.ledger, sprint_ab.compare(data), at="t2")
        self.assertEqual(ctx.exception.code, "already_recorded")

    def test_a_no_verdict_result_is_not_written_as_a_row(self):
        data = record()
        data["commits"] = []
        result = sprint_ab.compare(data)
        self.assertIsNone(sprint_ab.write(self.conn, self.ledger, result))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ab_verdicts"
                                           ).fetchone()[0], 0)

    def test_a_waiver_names_its_item_and_its_verdict(self):
        data = record()
        data["repeat"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        result = sprint_ab.compare(data, waivers={"t/y.py::Y.a": "C-U0001"})
        written = sprint_ab.write(self.conn, self.ledger, result, at="t")
        row = self.conn.execute("SELECT * FROM waivers WHERE verdict_id=?",
                                (written,)).fetchone()
        self.assertEqual(row["item"], "t/y.py::Y.a")
        self.assertEqual(row["owner_source_id"], "C-U0001")

    def test_a_test_that_differs_is_written_as_not_measured(self):
        data = record()
        data["repeat"]["tests"]["t/y.py::Y.a"]["result"] = "fail"
        result = sprint_ab.compare(data)
        written = sprint_ab.write(self.conn, self.ledger, result, at="t")
        row = self.conn.execute("SELECT verdict FROM ab_verdicts WHERE id=?",
                                (written,)).fetchone()
        self.assertEqual(row["verdict"], "NOT_MEASURED")
        item = self.conn.execute("SELECT result FROM ab_items WHERE verdict_id=? "
                                 "AND path=?", (written, "t/y.py::Y.a")).fetchone()
        self.assertEqual(item["result"], "not_measured")


class CommandLine(unittest.TestCase):
    def test_the_cli_refuses_to_record_without_a_ledger(self):
        tmp = Path(tempfile.mkdtemp(prefix="s11-ab-cli2-"))
        try:
            path = tmp / "record.json"
            path.write_text(json.dumps(record()), encoding="utf-8")
            code = sprint_ab.main(["--record", str(path),
                                   "--control", str(tmp / "control.db")])
            self.assertEqual(code, 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_cli_refuses_a_missing_record(self):
        tmp = Path(tempfile.mkdtemp(prefix="s11-ab-cli-"))
        try:
            code = sprint_ab.main(["--record", str(tmp / "absent.json")])
            self.assertEqual(code, 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
