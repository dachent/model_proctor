#!/usr/bin/env python3
"""core/quarantine.py: ok only for a complete, consistent, decided pass.

CTL-5 (5 #10; 5.1 Sprint 2026-12 row). Round 2 turns every row of the decision
table in `docs/steps/S4.md` into a test: a flip quarantines, a re-trigger is not a
pass, a failure stays a failure (twice failed, a regression), a serial entry is
undecided until the alone run decides it, and an alone run counts only when it is
new, on the entry's commit, on the red run's tree, marked `run_alone: true` and
passing.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "quarantine.py"
TEST_ID = "pkg/tests/test_x.py::T::t"
A = "a" * 40
B = "b" * 40
C = "c" * 40
DIGEST = "1" * 64
DIGEST2 = "2" * 64


def load():
    spec = importlib.util.spec_from_file_location("_quarantine_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(name, outcome, sha=A, tree="t1", alone=None):
    row = {"run_id": f"run-{name}", "sha": sha, "tree": tree, "outcome": outcome}
    if alone is not None:
        row["run_alone"] = alone
    return row


def serial_entry(**over):
    entry = {"test": TEST_ID, "ticket": "PROJ-7", "commit": C,
             "logs": [DIGEST, DIGEST2], "reason": "load-sensitive"}
    entry.update(over)
    return entry


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def decide(self, red=None, green=None, alone=None, entries=()):
        return self.mod.decide(TEST_ID, red or run("red", "failed"),
                               green or run("green", "passed", sha=B),
                               alone=alone, serial_entries=entries)


class Flip(Base):
    def test_a_same_tree_flip_is_quarantined(self):
        verdict = self.decide()
        self.assertEqual(verdict["action"], "quarantine")
        self.assertEqual(verdict["code"], "same_tree_flip")

    def test_a_different_tree_is_a_repair_not_a_flip(self):
        verdict = self.decide(green=run("green", "passed", sha=B, tree="t9"))
        self.assertEqual(verdict["action"], "allow")
        self.assertEqual(verdict["code"], "repaired_on_another_tree")

    def test_tree_names_are_compared_exactly(self):
        verdict = self.decide(red=run("red", "failed", tree="ABC"),
                              green=run("green", "passed", sha=B, tree="abc"))
        self.assertEqual(verdict["code"], "repaired_on_another_tree")

    def test_one_commit_on_two_trees_is_inconsistent(self):
        verdict = self.decide(green=run("green", "passed", sha=A, tree="t2"))
        self.assertEqual(verdict["action"], "failed")
        self.assertEqual(verdict["code"], "run_inconsistent")


class Outside(Base):
    """60: the record's real path must lie outside the repo and its git dir."""

    def setUp(self):
        super().setUp()
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="outside-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@e"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                           capture_output=True)
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "serial.json").write_text("{}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "one"],
                       check=True, capture_output=True)
        self.outside = self.tmp / "artifact" / "serial-run.json"
        self.outside.parent.mkdir()
        self.outside.write_text("{}", encoding="utf-8")

    def test_a_path_outside_is_allowed_and_one_inside_is_not(self):
        self.assertTrue(self.mod.outside_repository(self.repo, self.outside))
        self.assertFalse(self.mod.outside_repository(
            self.repo, self.repo / "docs" / "serial.json"))
        # another letter case is the same file on this filesystem
        self.assertFalse(self.mod.outside_repository(
            self.repo, Path(str(self.repo / "DOCS" / "SERIAL.json"))))
        # the git directory itself
        self.assertFalse(self.mod.outside_repository(
            self.repo, self.repo / ".git" / "config"))

    def test_a_junction_into_the_repo_is_inside(self):
        link = self.tmp / "link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link),
                               str(self.repo)], capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("mklink /J is not available: %s" % made.stderr)
        self.assertFalse(self.mod.outside_repository(
            self.repo, link / "docs" / "serial.json"))

    def test_a_worktree_s_common_dir_is_inside_too(self):
        """61 (2a): a linked worktree's common dir and its siblings are inside."""
        link = self.tmp / "linked"
        made = subprocess.run(["git", "-C", str(self.repo), "worktree", "add",
                               "-q", "--detach", str(link)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("git worktree is not available: %s" % made.stderr)
        self.addCleanup(subprocess.run,
                        ["git", "-C", str(self.repo), "worktree", "remove",
                         "--force", str(link)], capture_output=True)
        common = subprocess.run(
            ["git", "-C", str(link), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True).stdout.strip()
        common_path = Path(common) if os.path.isabs(common) else Path(link) / common
        self.assertFalse(self.mod.outside_repository(
            link, common_path / "config"))
        # this checkout's own HEAD is inside too, and a sibling's admin dir
        self.assertFalse(self.mod.outside_repository(
            link, common_path / "worktrees"))

    def test_a_folder_git_cannot_answer_for_is_undecided(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertIsNone(self.mod.outside_repository(plain, self.outside))


class Shape(Base):
    def test_a_run_row_that_is_not_an_object_is_document_shape(self):
        with self.assertRaises(self.mod.QuarantineRefused) as caught:
            self.mod._run(["not an object"], "runs[0]")
        self.assertEqual(caught.exception.code, "document_shape")


class Retrigger(Base):
    def test_a_second_run_of_the_same_commit_is_not_a_pass(self):
        verdict = self.decide(green=run("green", "passed", sha=A))
        self.assertEqual(verdict["action"], "quarantine")
        self.assertEqual(verdict["code"], "retrigger_not_a_pass")


class Failures(Base):
    def test_two_failed_runs_are_a_failure_not_a_pass(self):
        verdict = self.decide(green=run("green", "failed", sha=B))
        self.assertEqual(verdict["action"], "failed")
        self.assertEqual(verdict["code"], "both_runs_failed")

    def test_two_failed_runs_on_two_trees_are_still_a_failure(self):
        verdict = self.decide(green=run("green", "failed", sha=B, tree="t2"))
        self.assertEqual(verdict["code"], "both_runs_failed")

    def test_a_pass_then_a_failure_is_a_regression(self):
        verdict = self.decide(red=run("red", "passed"),
                              green=run("green", "failed", sha=B))
        self.assertEqual(verdict["action"], "failed")
        self.assertEqual(verdict["code"], "regression")

    def test_two_passes_are_no_flip(self):
        verdict = self.decide(red=run("red", "passed"),
                              green=run("green", "passed", sha=B))
        self.assertEqual(verdict["action"], "allow")
        self.assertEqual(verdict["code"], "no_flip")


class Serial(Base):
    def test_a_serial_entry_without_an_alone_run_is_undecided(self):
        verdict = self.decide(entries=[serial_entry()])
        self.assertEqual(verdict["action"], "undecided")
        self.assertEqual(verdict["code"], "serial_run_alone")

    def test_passing_alone_keeps_the_red_run_red(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("alone", "passed", sha=C, alone=True))
        self.assertEqual(verdict["action"], "allow")
        self.assertEqual(verdict["code"], "serial_passed")

    def test_a_test_that_also_fails_alone_stays_a_failure(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("alone", "failed", sha=C, alone=True))
        self.assertEqual(verdict["action"], "failed")
        self.assertEqual(verdict["code"], "fails_alone")

    def test_an_alone_run_not_marked_alone_is_not_evidence(self):
        for value in (None, "no", False, "true"):
            with self.subTest(run_alone=value):
                verdict = self.decide(entries=[serial_entry()],
                                      alone=run("alone", "passed", sha=C,
                                                alone=value))
                self.assertEqual(verdict["code"], "alone_run_not_alone")

    def test_an_alone_run_on_another_commit_is_not_evidence(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("alone", "passed", sha="d" * 40, alone=True))
        self.assertEqual(verdict["code"], "alone_run_other_commit")

    def test_the_whole_serial_sequence_decides_on_the_entry_commit(self):
        """Red on the code tree, the entry commit carries the list, the alone run
        decides there; the alone run's tree is never compared with the red tree."""
        entry = serial_entry()
        verdict = self.decide(entries=[entry],
                              alone=run("alone", "passed", sha=entry["commit"],
                                        tree="t2", alone=True))
        self.assertEqual(verdict["action"], "allow")
        self.assertEqual(verdict["code"], "serial_passed")

    def test_an_alone_run_that_reuses_a_run_id_is_not_evidence(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("green", "passed", sha=C, alone=True))
        self.assertEqual(verdict["code"], "alone_run_not_new")

    def test_an_entry_without_its_ticket_or_logs_is_refused(self):
        for broken in (serial_entry(ticket=""), serial_entry(logs=[DIGEST]),
                       serial_entry(logs=["not-a-digest-here-padded-" + "x" * 7,
                                          DIGEST2]),
                       serial_entry(logs=[DIGEST, DIGEST]),
                       serial_entry(logs=["0" * 64, DIGEST2]),
                       serial_entry(commit="n/a"), serial_entry(ticket="x")):
            with self.subTest(entry=broken):
                self.assertEqual(self.mod.entry_problem(broken),
                                 "serial_entry_incomplete")

    def test_a_complete_entry_has_no_problem(self):
        self.assertIsNone(self.mod.entry_problem(serial_entry()))


class List(Base):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl5-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, text, name="serial.json"):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8", newline="")
        return path

    def test_a_missing_serial_list_is_refused_not_read_as_empty(self):
        with self.assertRaises(self.mod.QuarantineRefused) as ctx:
            self.mod.load_serial(self.tmp / "absent.json")
        self.assertEqual(ctx.exception.code, "serial_list_unreadable")

    def test_a_corrupt_serial_list_is_refused(self):
        with self.assertRaises(self.mod.gate_base.InputRefused):
            self.mod.load_serial(self.write("[{"))

    def test_an_empty_list_is_legal(self):
        self.assertEqual(self.mod.load_serial(self.write("[]")), [])

    def test_two_entries_for_one_test_are_refused(self):
        path = self.write(json.dumps([serial_entry(), serial_entry()]))
        with self.assertRaises(self.mod.QuarantineRefused) as ctx:
            self.mod.load_serial(path)
        self.assertEqual(ctx.exception.code, "serial_entry_duplicate")


class History(Base):
    def test_an_empty_history_is_refused(self):
        with self.assertRaises(self.mod.QuarantineRefused) as ctx:
            self.mod.evaluate({"tests": []})
        self.assertEqual(ctx.exception.code, "history_empty")

    def test_an_unknown_outcome_is_refused(self):
        for outcome in ("skipped", "error"):
            with self.subTest(outcome=outcome):
                document = {"tests": [{"test": TEST_ID, "red": run("red", "failed"),
                                       "green": run("green", outcome, sha=B)}]}
                with self.assertRaises(self.mod.QuarantineRefused) as ctx:
                    self.mod.evaluate(document)
                self.assertEqual(ctx.exception.code, "run_outcome_unknown")

    def test_the_same_test_twice_is_refused(self):
        document = {"tests": [
            {"test": TEST_ID, "red": run("red", "failed"),
             "green": run("green", "passed", sha=B)},
            {"test": TEST_ID, "red": run("red2", "failed"),
             "green": run("green2", "passed", sha="e" * 40)}]}
        with self.assertRaises(self.mod.QuarantineRefused) as ctx:
            self.mod.evaluate(document)
        self.assertEqual(ctx.exception.code, "duplicate_test_rows")

    def test_the_gate_answer_separates_the_three_refusals(self):
        quarantined = self.mod.evaluate({"tests": [{
            "test": TEST_ID, "red": run("red", "failed"),
            "green": run("green", "passed", sha=B)}]})
        self.assertFalse(quarantined["ok"])
        self.assertEqual(quarantined["code"], "quarantined")
        failed = self.mod.evaluate({"tests": [{
            "test": TEST_ID, "red": run("red", "failed"),
            "green": run("green", "failed", sha=B)}]})
        self.assertEqual(failed["code"], "failed")
        undecided = self.mod.evaluate({"tests": [{
            "test": TEST_ID, "red": run("red", "failed"),
            "green": run("green", "passed", sha=B)}]}, [serial_entry()])
        self.assertEqual(undecided["code"], "undecided")

    def test_a_repaired_tree_passes(self):
        report = self.mod.evaluate({"tests": [{
            "test": TEST_ID, "red": run("red", "failed"),
            "green": run("green", "passed", sha=B, tree="t9")}]})
        self.assertTrue(report["ok"], report)
        self.assertIsNone(report["code"])


class Cli(Base):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl5-cli-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def go(self, tests, serial):
        history = self.tmp / "history.json"
        history.write_text(json.dumps({"tests": tests}), encoding="utf-8")
        serial_path = self.tmp / "serial.json"
        serial_path.write_text(json.dumps(serial), encoding="utf-8")
        return subprocess.run([sys.executable, str(MODULE), "--history", str(history),
                               "--serial", str(serial_path)],
                              capture_output=True, text=True, timeout=120)

    def test_the_cli_exits_one_on_a_flip(self):
        run_ = self.go([{"test": TEST_ID, "red": run("red", "failed"),
                         "green": run("green", "passed", sha=B)}], [])
        self.assertEqual(run_.returncode, 1, run_.stdout + run_.stderr)
        self.assertEqual(json.loads(run_.stdout)["code"], "quarantined")

    def test_the_cli_passes_a_serial_entry_that_passed_alone(self):
        run_ = self.go([{"test": TEST_ID, "red": run("red", "failed"),
                         "green": run("green", "passed", sha=B),
                         "alone": run("alone", "passed", sha=C, alone=True)}],
                       [serial_entry()])
        self.assertEqual(run_.returncode, 0, run_.stdout + run_.stderr)


if __name__ == "__main__":
    unittest.main()
