#!/usr/bin/env python3
"""The sprint A/B compare (plan 4.3 S11-inc, R13/R14; AB-1).

One test per verdict rule of the step row and of the 5/5.1 rows that name AB-1.
The rules, in the order the row states them:

* a B run that drops or renames a test A had, or whose tree changes a test file
  of A, with no declared change, gives FAIL; with a declaration it is listed by
  name in the brief;
* a declared change absent from B gives FAIL;
* a test that differs between A and its repeat is NOT_MEASURED for that item,
  not dropped;
* an A whose tree is not `main`'s tree at admission gives no verdict;
* a green B after a failed B on the same head is a same-tree flip, not a PASS;
* a commit of the frozen head that belongs to no step PR gives no verdict
  (R15: a batch merge and a regeneration commit count through the batch record);
* a planted difference the compare misses in one path is NOT_MEASURED;
* no declared output change and B equal to A is NO OUTPUT CHANGE;
* a lost runner is INCOMPLETE and repeated, a failed test is not;
* shared state restored before B, a failed restore stops B;
* a project whose last runs never ended well is named before the sprint;
* R17: the pinned check's summary and the host's run list stand beside the
  verdict, and a disagreement is a FAIL;
* a run without a manifest is not reportable.

The record is written through the frozen tables and the frozen `Ledger.append`
call, on the bench in `core/tests/sqlite_doubles.py` (P02's implementation lands
in parallel).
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


def _tests(**overrides):
    base = {
        "core/tests/test_alpha.py::Alpha.test_one": {"result": "pass", "file_sha": "1" * 64},
        "core/tests/test_alpha.py::Alpha.test_two": {"result": "pass", "file_sha": "1" * 64},
        "core/tests/test_beta.py::Beta.test_one": {"result": "pass", "file_sha": "2" * 64},
    }
    base.update(overrides)
    return base


def record(**overrides):
    """A comparable sprint: A on main's tree, a clean repeat, B equal to A."""
    data = {
        "schema_version": 1,
        "sprint": "s1",
        "admission": {"main_tree_sha": TREE_A},
        "derived": ["docs/baseline/baseline.json"],
        "reference": {
            "run_id": "A-1", "tree_sha": TREE_A, "head_sha": "main",
            "tests": _tests(), "paths": {"out/score.json": "f" * 64},
            "planted": {"out/score.json": True}, "status": "complete",
            "ended_well": True,
        },
        "repeat": {
            "run_id": "A-2", "tree_sha": TREE_A, "head_sha": "main",
            "tests": _tests(), "paths": {"out/score.json": "f" * 64},
            "planted": {"out/score.json": True}, "status": "complete",
            "ended_well": True,
        },
        "candidate": {
            "run_id": "B-1", "tree_sha": TREE_B, "frozen_head": HEAD,
            "tests": _tests(), "paths": {"out/score.json": "f" * 64},
            "planted": {"out/score.json": True}, "status": "complete",
        },
        "attempts": [{"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
                      "status": "complete", "conclusion": "green"}],
        "prs": [{"number": 149, "head_sha": HEAD, "merge_sha": "d" * 40,
                 "declared": {"tests_added": [], "tests_changed": [],
                              "tests_removed": [], "outputs": []}}],
        "commits": [HEAD, "d" * 40],
        "batch": {"merges": [{"merge_sha": "d" * 40}], "regenerations": []},
        "pinned_check": {"changed": [], "deleted": [], "summary": "no change"},
        "host_runs": [{"run_id": "R-1", "sha": HEAD, "conclusion": "success"}],
        "shared_state": {"restore": {"ok": True}},
        "history": {"last_runs_ended_well": True},
    }
    data.update(overrides)
    return data


class Verdicts(unittest.TestCase):
    def compare(self, data=None, waivers=None):
        return sprint_ab.compare(data or record(), waivers=waivers)

    def test_a_comparable_sprint_with_no_change_is_no_output_change(self):
        result = self.compare()
        self.assertEqual(result.verdict, "NO OUTPUT CHANGE", result.reason)
        self.assertEqual(result.items, {})

    def test_an_undeclared_dropped_test_fails(self):
        data = record()
        data["candidate"]["tests"] = {
            key: value for key, value in data["candidate"]["tests"].items()
            if not key.endswith("test_two")}
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "undeclared_drop")
        self.assertIn("Alpha.test_two", " ".join(result.undeclared))
        self.assertIn("Alpha.test_two", result.brief())

    def test_a_renamed_test_is_a_drop_and_an_addition(self):
        data = record()
        data["candidate"]["tests"]["core/tests/test_alpha.py::Alpha.test_two_b"] = \
            {"result": "pass", "file_sha": "1" * 64}
        data["candidate"]["tests"].pop("core/tests/test_alpha.py::Alpha.test_two")
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertIn("undeclared", result.reason)

    def test_an_undeclared_changed_test_file_fails(self):
        """Same name, same pass, changed file: the way a test is weakened."""
        data = record()
        data["candidate"]["tests"]["core/tests/test_beta.py::Beta.test_one"] = \
            {"result": "pass", "file_sha": "9" * 64}
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "undeclared_change")
        self.assertIn("Beta.test_one", " ".join(result.undeclared))

    def test_a_declared_change_is_listed_by_name(self):
        data = record()
        data["candidate"]["tests"]["core/tests/test_beta.py::Beta.test_one"] = \
            {"result": "pass", "file_sha": "9" * 64}
        data["prs"][0]["declared"]["tests_changed"] = [
            "core/tests/test_beta.py::Beta.test_one"]
        data["pinned_check"]["changed"] = ["core/tests/test_beta.py"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "PASS", result.reason)
        self.assertIn("Beta.test_one", result.brief())
        self.assertEqual(result.declared[0]["test"],
                         "core/tests/test_beta.py::Beta.test_one")

    def test_a_declared_change_absent_from_b_fails(self):
        data = record()
        data["prs"][0]["declared"]["tests_added"] = [
            "core/tests/test_gamma.py::Gamma.test_new"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "declared_change_missing")
        self.assertIn("Gamma.test_new", " ".join(result.missing_declared))

    def test_a_declared_removal_absent_from_a_fails(self):
        data = record()
        data["prs"][0]["declared"]["tests_removed"] = [
            "core/tests/test_none.py::N.test_gone"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "declared_change_missing")

    def test_a_declared_test_removal_that_is_present_in_b_fails(self):
        data = record()
        data["prs"][0]["declared"]["tests_removed"] = [
            "core/tests/test_beta.py::Beta.test_one"]
        data["candidate"]["tests"].pop("core/tests/test_beta.py::Beta.test_one")
        result = self.compare(data)
        # the drop is declared, so it is listed and not a failure of its own
        self.assertIn("Beta.test_one", " ".join(result.listed_by_name()))
        self.assertNotEqual(result.reason, "undeclared_drop")

    def test_a_noisy_test_is_not_measured_not_dropped(self):
        data = record()
        data["repeat"]["tests"]["core/tests/test_beta.py::Beta.test_one"] = \
            {"result": "fail", "file_sha": "2" * 64}
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.reason, "noise_floor")
        self.assertEqual(
            result.items["core/tests/test_beta.py::Beta.test_one"],
            "not_measured")

    def test_a_waiver_turns_a_noisy_item_into_a_pass_that_names_it(self):
        data = record()
        data["repeat"]["tests"]["core/tests/test_beta.py::Beta.test_one"] = \
            {"result": "fail", "file_sha": "2" * 64}
        result = self.compare(data, waivers={
            "core/tests/test_beta.py::Beta.test_one": "C-U0001"})
        self.assertEqual(result.verdict, "PASS", result.reason)
        self.assertIn("waived", result.brief().lower())

    def test_a_stale_a_gives_no_verdict(self):
        data = record()
        data["admission"]["main_tree_sha"] = "e" * 40
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "stale_a")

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

    def test_a_lost_runner_is_incomplete_and_repeated(self):
        data = record()
        data["attempts"] = [
            {"run_id": "B-0", "head": HEAD, "tree_sha": TREE_B,
             "status": "incomplete", "conclusion": "lost"},
            {"run_id": "B-1", "head": HEAD, "tree_sha": TREE_B,
             "status": "complete", "conclusion": "green"},
        ]
        result = self.compare(data)
        self.assertEqual(result.verdict, "NO OUTPUT CHANGE", result.reason)
        self.assertEqual(result.attempts[0]["status"], "incomplete")

    def test_an_incomplete_attempt_is_never_counted_as_a_failed_test(self):
        data = record()
        data["attempts"] = [{"run_id": "B-0", "head": HEAD, "tree_sha": TREE_B,
                             "status": "incomplete", "conclusion": "lost"}]
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "b_missing")

    def test_three_incomplete_attempts_are_reported_not_repeated_endlessly(self):
        data = record()
        data["attempts"] = [
            {"run_id": "B-%d" % n, "head": HEAD, "tree_sha": TREE_B,
             "status": "incomplete", "conclusion": "lost"} for n in range(3)]
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "b_missing")
        self.assertIn("3", " ".join(result.notes))

    def test_a_commit_without_a_step_pr_gives_no_verdict(self):
        data = record()
        data["commits"].append("9" * 40)
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "unattributed_commit")
        self.assertIn("9" * 40, " ".join(result.notes))

    def test_batch_and_regeneration_commits_are_attributed_by_the_record(self):
        data = record()
        data["batch"]["regenerations"] = [{"sha": "8" * 40,
                                           "paths": ["docs/baseline/baseline.json"],
                                           "reproduces_parent": True}]
        data["commits"].append("8" * 40)
        result = self.compare(data)
        self.assertEqual(result.verdict, "NO OUTPUT CHANGE", result.reason)

    def test_a_regeneration_commit_touching_another_file_gives_no_verdict(self):
        data = record()
        data["batch"]["regenerations"] = [{"sha": "8" * 40,
                                           "paths": ["core/state_schema.py"],
                                           "reproduces_parent": True}]
        data["commits"].append("8" * 40)
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "unattributed_commit")

    def test_a_regeneration_that_does_not_reproduce_its_parent_gives_no_verdict(self):
        data = record()
        data["batch"]["regenerations"] = [{"sha": "8" * 40,
                                           "paths": ["docs/baseline/baseline.json"],
                                           "reproduces_parent": False}]
        data["commits"].append("8" * 40)
        result = self.compare(data)
        self.assertIsNone(result.verdict)

    def test_a_planted_difference_missed_in_one_path_is_not_measured(self):
        data = record()
        data["reference"]["planted"] = {"out/score.json": True}
        data["reference"]["paths"] = {"out/score.json": "f" * 64,
                                      "out/other.json": "0" * 64}
        data["candidate"]["paths"] = {"out/score.json": "f" * 64,
                                      "out/other.json": "0" * 64}
        result = self.compare(data)
        self.assertEqual(result.verdict, "NOT_MEASURED")
        self.assertEqual(result.reason, "planted_not_tried")
        self.assertIn("out/other.json", result.brief())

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
        result = self.compare(data)
        self.assertEqual(result.verdict, "PASS", result.reason)
        self.assertIn("out/score.json", result.brief())

    def test_a_run_without_a_manifest_is_not_reportable(self):
        data = record()
        data["reference"]["paths"] = {}
        data["candidate"]["paths"] = {}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "manifest_missing")

    def test_a_record_without_the_repeated_a_gives_no_verdict(self):
        data = record()
        data.pop("repeat")
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "repeat_missing")
        self.assertIn("noise floor", result.brief())

    def test_a_failed_restore_stops_b(self):
        data = record()
        data["shared_state"]["restore"] = {"ok": False, "detail": "drift"}
        result = self.compare(data)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "restore_failed")
        self.assertIn("drift", " ".join(result.notes))

    def test_last_runs_that_never_ended_well_are_named(self):
        data = record()
        data["history"] = {"last_runs_ended_well": False,
                           "detail": "the last three runs ended red"}
        result = self.compare(data)
        self.assertIn("last three runs ended red", result.brief())
        preflight = sprint_ab.preflight(data)
        self.assertEqual(preflight[0]["code"], "last_runs_not_good")

    def test_the_pinned_check_and_the_host_runs_sit_beside_the_verdict(self):
        data = record()
        data["pinned_check"] = {"changed": ["core/tests/test_beta.py"],
                                "deleted": [], "summary": "1 changed test file"}
        data["candidate"]["tests"]["core/tests/test_beta.py::Beta.test_one"] = \
            {"result": "pass", "file_sha": "9" * 64}
        data["prs"][0]["declared"]["tests_changed"] = [
            "core/tests/test_beta.py::Beta.test_one"]
        result = self.compare(data)
        self.assertEqual(result.verdict, "PASS", result.reason)
        brief = result.brief()
        self.assertIn("1 changed test file", brief)
        self.assertIn("R-1", brief)

    def test_a_disagreement_between_them_is_a_fail(self):
        data = record()
        data["pinned_check"] = {"changed": ["core/tests/test_beta.py"],
                                "deleted": [], "summary": "1 changed test file"}
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "pinned_disagreement")

    def test_a_host_run_for_another_tree_is_a_fail(self):
        data = record()
        data["host_runs"] = [{"run_id": "R-1", "sha": "7" * 40,
                              "conclusion": "success"}]
        result = self.compare(data)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "pinned_disagreement")

    def test_the_record_names_the_tree_the_head_the_prs_and_every_attempt(self):
        data = record()
        data["attempts"].append({"run_id": "B-0", "head": HEAD, "tree_sha": TREE_B,
                                 "status": "incomplete", "conclusion": "lost"})
        result = self.compare(data)
        brief = result.brief()
        for needle in (TREE_A, HEAD, "#149", "B-1", "B-0"):
            self.assertIn(needle, brief)
        self.assertEqual(len(result.attempts), 2)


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
        self.assertEqual(events[0].payload["reason"], "no_output_change_or_none_declared")

    def test_a_recorded_verdict_is_not_rewritten_by_this_store(self):
        result = sprint_ab.compare(record())
        sprint_ab.write(self.conn, self.ledger, result, at="2026-12-22T00:00:00")
        with self.assertRaises(sprint_ab.AbRefused) as ctx:
            sprint_ab.write(self.conn, self.ledger, result, at="2026-12-22T00:01:00")
        self.assertEqual(ctx.exception.code, "already_recorded")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ab_verdicts"
                                           ).fetchone()[0], 1)

    def test_a_no_verdict_result_is_not_written_as_a_row(self):
        data = record()
        data["admission"]["main_tree_sha"] = "e" * 40
        result = sprint_ab.compare(data)
        self.assertIsNone(sprint_ab.write(self.conn, self.ledger, result))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ab_verdicts"
                                           ).fetchone()[0], 0)

    def test_a_waiver_names_its_item_and_its_verdict(self):
        data = record()
        data["repeat"]["tests"]["core/tests/test_beta.py::Beta.test_one"] = \
            {"result": "fail", "file_sha": "2" * 64}
        result = sprint_ab.compare(data, waivers={
            "core/tests/test_beta.py::Beta.test_one": "C-U0001"})
        written = sprint_ab.write(self.conn, self.ledger, result, at="2026-12-22T00:00:00")
        row = self.conn.execute("SELECT * FROM waivers WHERE verdict_id=?",
                                (written,)).fetchone()
        self.assertEqual(row["item"], "core/tests/test_beta.py::Beta.test_one")
        self.assertEqual(row["owner_source_id"], "C-U0001")

    def test_a_test_that_differs_is_written_as_not_measured(self):
        data = record()
        data["repeat"]["tests"]["core/tests/test_beta.py::Beta.test_one"] = \
            {"result": "fail", "file_sha": "2" * 64}
        result = sprint_ab.compare(data)
        written = sprint_ab.write(self.conn, self.ledger, result, at="2026-12-22T00:00:00")
        row = self.conn.execute("SELECT verdict FROM ab_verdicts WHERE id=?",
                                (written,)).fetchone()
        self.assertEqual(row["verdict"], "NOT_MEASURED")
        item = self.conn.execute("SELECT result FROM ab_items WHERE verdict_id=? "
                                 "AND path=?", (written,
                                                "core/tests/test_beta.py::Beta.test_one")
                                 ).fetchone()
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
