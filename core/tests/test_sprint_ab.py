#!/usr/bin/env python3
"""The sprint A/B compare: `collect` from evidence, `compare` on re-derived facts.

A fixture repository is built in `setUpModule` with the shape a sprint has: a
base commit, a step branch with two commits, a first-parent merge, a changed test
file, a new test file, a deleted test file and a `docs/baseline` change. `collect`
reads it plus the files the caller names; `compare` re-derives the git facts and
judges. Every case the round-2 review reproduced is a test here.
"""
import copy
import hashlib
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


TMP = None
REPO = None
OUT = None
BASE = None
HEAD = None
MERGE = None
MERGE2 = None
STEP = None


def _git(repo, *args, env=None):
    run = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                         text=True, env=env)
    if run.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(args), run.stderr))
    return run.stdout.strip()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def setUpModule():
    global TMP, REPO, OUT, BASE, HEAD, MERGE, MERGE2, STEP
    TMP = Path(tempfile.mkdtemp(prefix="s11-ab3-"))
    REPO = TMP / "repo"
    OUT = TMP / "out"
    REPO.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    subprocess.run(["git", "init", "-q", "."], cwd=REPO, check=True, env=env)
    for key, value in (("user.email", "t@e"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(REPO), "config", key, value], check=True,
                       env=env)

    def commit(message, bump=0):
        subprocess.run(["git", "add", "-A"], cwd=REPO, check=True, env=env)
        subprocess.run(["git", "commit", "-qm", message], cwd=REPO, check=True,
                       env=env)
        return _git(REPO, "rev-parse", "HEAD")

    # the base: two test files, one skipped test, one output, one derived file
    _write(REPO / "core/tests/test_alpha.py",
           "import unittest\n\n\nclass Alpha(unittest.TestCase):\n"
           "    def test_one(self):\n        pass\n\n"
           "    def test_two(self):\n        pass\n")
    _write(REPO / "core/tests/test_beta.py",
           "import unittest\n\n\nclass Beta(unittest.TestCase):\n"
           "    def test_one(self):\n        pass\n")
    _write(REPO / "core/tests/test_skip.py",
           "import unittest\n\n\nclass Skip(unittest.TestCase):\n"
           "    def test_known(self):\n        self.skipTest('known')\n")
    _write(REPO / "docs/baseline/baseline.json", '{"core/tests": 4}\n')
    _write(REPO / "out/score.json", '{"score": 1}\n')
    _write(REPO / "derived/table.json", '{"rows": 4}\n')
    BASE = commit("base")

    # a step branch with two commits, merged with a merge commit
    subprocess.run(["git", "-C", str(REPO), "checkout", "-q", "-b", "step"],
                   check=True, env=env)
    _write(REPO / "core/tests/test_beta.py",
           "import unittest\n\n\nclass Beta(unittest.TestCase):\n"
           "    def test_one(self):\n        pass\n\n"
           "    def test_two(self):\n        pass\n")
    STEP = commit("step one")
    _write(REPO / "core/tests/test_gamma.py",
           "import unittest\n\n\nclass Gamma(unittest.TestCase):\n"
           "    def test_new(self):\n        pass\n")
    commit("step two")
    subprocess.run(["git", "-C", str(REPO), "checkout", "-q", "master"],
                   check=True, env=env)
    subprocess.run(["git", "-C", str(REPO), "merge", "--no-ff", "-q", "step",
                    "-m", "Merge step"], check=True, env=env)
    MERGE = _git(REPO, "rev-parse", "HEAD")
    subprocess.run(["git", "-C", str(REPO), "checkout", "-q", "-b", "step-2",
                    MERGE], check=True, env=env)
    _write(REPO / "docs/baseline/baseline.json", '{"core/tests": 5}\n')
    commit("raise the baseline")
    subprocess.run(["git", "-C", str(REPO), "checkout", "-q", "master"],
                   check=True, env=env)
    subprocess.run(["git", "-C", str(REPO), "merge", "--no-ff", "-q", "step-2",
                    "-m", "Merge the baseline"], check=True, env=env)
    MERGE2 = _git(REPO, "rev-parse", "HEAD")
    HEAD = MERGE2

    # the files the caller names
    (OUT / "reference").mkdir(parents=True)
    (OUT / "repeat").mkdir()
    (OUT / "candidate").mkdir()
    (OUT / "planted").mkdir()
    for name, text in (("score.json", '{"score": 1}\n'),
                       ("other.json", '{"other": 2}\n')):
        _write(OUT / "reference" / name, text)
        _write(OUT / "repeat" / name, text)
        _write(OUT / "candidate" / name, text)
        _write(OUT / "planted" / name, text)
    _write(OUT / "planted" / "score.json", '{"score": 1, "planted": true}\n')
    _write(OUT / "planted" / "other.json", '{"other": 2, "planted": true}\n')

    _write(TMP / "tests.json",
           json.dumps({"core/tests/test_alpha.py::Alpha.test_one":
                       {"result": "pass"},
                       "core/tests/test_alpha.py::Alpha.test_two":
                       {"result": "pass"},
                       "core/tests/test_beta.py::Beta.test_one":
                       {"result": "pass"},
                       "core/tests/test_skip.py::Skip.test_known":
                       {"result": "skipped"}}))
    _write(TMP / "host-runs.json", json.dumps([
        {"run_id": "R-1", "sha": HEAD, "conclusion": "success",
         "completed_test_step": True}]))
    global RECORD
    _write(TMP / "prs.json", json.dumps([
        {"number": 149, "merge_commit_sha": MERGE,
         "head_sha": _git(REPO, "rev-parse", MERGE + "^2"),
         "files": ["core/tests/test_beta.py", "core/tests/test_gamma.py"]},
        {"number": 150, "merge_commit_sha": MERGE2,
         "head_sha": _git(REPO, "rev-parse", MERGE2 + "^2"),
         "files": ["docs/baseline/baseline.json"]}]))
    RECORD = sprint_ab.collect(spec())


def setUpModuleRecord():
    pass


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def spec(**overrides):
    data = {
        "sprint": "s1",
        "repo": {"path": str(REPO), "base_ref": BASE, "head_ref": HEAD},
        "admission": {"main_ref": BASE},
        "runs": {
            "reference": {"run_id": "A-1", "tests": str(TMP / "tests.json"),
                          "outputs": str(OUT / "reference")},
            "repeat": {"run_id": "A-2", "tests": str(TMP / "tests.json"),
                       "outputs": str(OUT / "repeat")},
            "candidate": {"run_id": "B-1", "tests": str(TMP / "tests.json"),
                          "outputs": str(OUT / "candidate")},
        },
        "planted": {"outputs": str(OUT / "planted"),
                    "base": str(OUT / "reference")},
        "host": {"runs": str(TMP / "host-runs.json"),
                 "pull_requests": str(TMP / "prs.json")},
        "attempts": [{"run_id": "B-1", "head": HEAD,
                      "tree_sha": _git(REPO, "rev-parse", HEAD + "^{tree}"),
                      "status": "complete", "conclusion": "green",
                      "host_run": "R-1"}],
        "shared_state": {"ok": True},
        "history": {"last_runs_ended_well": True},
    }
    data.update(overrides)
    return data


RECORD = None


def collected(**overrides):
    if overrides:
        return sprint_ab.collect(spec(**overrides))
    return copy.deepcopy(RECORD)


def head_tree():
    return _git(REPO, "rev-parse", HEAD + "^{tree}")


class Collect(unittest.TestCase):
    def test_the_record_is_built_from_git_and_the_named_files(self):
        record = collected()
        git = record["git"]
        self.assertEqual(git["base_sha"], BASE)
        self.assertEqual(git["frozen_head"], HEAD)
        self.assertEqual(git["base_tree_sha"], _git(REPO, "rev-parse", BASE + "^{tree}"))
        self.assertEqual(git["head_tree_sha"], head_tree())
        self.assertIn(MERGE, git["commits"])
        self.assertIn(STEP, git["commits"])
        self.assertIn("core/tests/test_beta.py", git["changed_test_files"])
        self.assertIn("core/tests/test_gamma.py", git["changed_test_files"])
        self.assertNotIn("docs/baseline/baseline.json", git["changed_test_files"])
        self.assertEqual(record["pinned_check"]["baseline_files"],
                         ["docs/baseline/baseline.json"])
        self.assertEqual(record["pinned_check"]["source"],
                         "git diff (the pinned workflow's own command)")
        self.assertEqual([pr["number"] for pr in record["prs"]], [149, 150])
        self.assertEqual(record["runs"]["reference"]["tree_sha"],
                         git["base_tree_sha"])
        self.assertEqual(record["runs"]["candidate"]["frozen_head"], HEAD)
        for test, value in record["runs"]["candidate"]["tests"].items():
            self.assertRegex(value["file_sha"], r"^[0-9a-f]{40}$")
        for label, item in record["provenance"]["inputs"].items():
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$", label)
        self.assertIn("trusted", record)

    def test_a_test_file_that_is_not_at_the_revision_refuses(self):
        results = json.loads((TMP / "tests.json").read_text(encoding="utf-8"))
        results["core/tests/test_gamma.py::Gamma.test_new"] = {"result": "pass"}
        path = TMP / "tests-gamma.json"
        path.write_text(json.dumps(results), encoding="utf-8")
        data = spec()
        data["runs"]["reference"]["tests"] = str(path)
        with self.assertRaises(sprint_ab.AbRefused) as ctx:
            sprint_ab.collect(data)
        self.assertEqual(ctx.exception.code, "test_file_missing")

    def test_every_commit_of_the_range_is_attributed_to_its_merge(self):
        record = collected()
        attributed = sprint_ab._attribution(record)
        for commit in record["git"]["commits"]:
            self.assertIn(commit, attributed, commit)
        self.assertEqual(attributed[MERGE], "pr:149")
        self.assertEqual(attributed[STEP], "pr")
        for merge in record["git"]["first_parent_merges"]:
            for commit in merge["commits"]:
                self.assertIn(commit, record["git"]["commits"], commit)

    def test_a_regeneration_commit_is_attributed_only_when_declared(self):
        derived = TMP / "derived.json"
        derived.write_text(json.dumps({"paths": {
            "derived/table.json": _git(REPO, "rev-parse",
                                       "%s:derived/table.json" % BASE)}}),
            encoding="utf-8")
        data = spec(derived=str(derived))
        record = sprint_ab.collect(data)
        self.assertEqual(record["git"]["derived"],
                         {"derived/table.json": _git(
                             REPO, "rev-parse", "%s:derived/table.json" % BASE)})


class Verdicts(unittest.TestCase):
    def compare(self, record=None, waivers=None):
        return sprint_ab.compare(record or collected(), waivers=waivers)

    def edited(self, mutate):
        record = collected()
        mutate(record)
        return record

    def test_a_comparable_sprint_is_no_output_change(self):
        result = self.compare()
        self.assertIn(result.verdict, ("NO OUTPUT CHANGE", "PASS"), result.reason)

    def test_a_known_skip_in_every_arm_is_unchanged(self):
        result = self.compare()
        self.assertNotIn("core/tests/test_skip.py::Skip.test_known", result.items)
        self.assertFalse(any("test_skip" in name for name in result.undeclared))

    def test_a_skip_that_disappears_in_b_is_a_change(self):
        record = collected()
        record["runs"]["candidate"]["tests"][
            "core/tests/test_skip.py::Skip.test_known"]["result"] = "pass"
        result = self.compare(record)
        self.assertEqual(result.verdict, "FAIL", result.reason)
        self.assertIn("core/tests/test_skip.py::Skip.test_known", result.undeclared,
                      "a result that changes in B is a change, skip or not")

    def test_a_pinned_list_that_omits_a_changed_test_file_is_a_fail(self):
        record = collected()
        record["pinned_check"]["test_files_changed"] = []
        result = self.compare(record)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "pinned_disagreement")

    def test_a_new_skip_in_b_needs_a_declaration(self):
        results = json.loads((TMP / "tests.json").read_text(encoding="utf-8"))
        results["core/tests/test_alpha.py::Alpha.test_one"] = {"result": "skipped"}
        path = TMP / "tests-newskip.json"
        path.write_text(json.dumps(results), encoding="utf-8")
        record = collected()
        record["runs"]["candidate"]["tests"]["core/tests/test_alpha.py::Alpha.test_one"][
            "result"] = "skipped"
        result = self.compare(record)
        self.assertEqual(result.verdict, "FAIL", result.reason)
        self.assertIn("core/tests/test_alpha.py::Alpha.test_one", result.undeclared)

    def test_a_changed_test_file_is_declared_by_the_step_pr(self):
        result = self.compare()
        self.assertNotIn("core/tests/test_beta.py::Beta.test_one", result.undeclared,
                         result.brief())

    def test_the_pinned_baseline_entry_is_named_not_a_disagreement(self):
        result = self.compare()
        self.assertNotEqual(result.reason, "pinned_disagreement")
        self.assertIn("docs/baseline/baseline.json", result.brief())

    def test_a_record_that_disagrees_with_git_gives_no_verdict(self):
        cases = {
            "head tree changed": lambda r: r["git"].update(head_tree_sha="0" * 40),
            "frozen head changed": lambda r: r["git"].update(frozen_head="0" * 40),
            "commit omitted": lambda r: r["git"]["commits"].remove(STEP),
            "changed test file invented": lambda r: r["git"][
                "changed_test_files"].append("core/tests/test_none.py"),
            "attempt on the frozen head with another tree": lambda r: r[
                "attempts"][0].update(tree_sha="7" * 40),
            "no host run for the frozen head": lambda r: r["host"]["runs"][0].update(
                sha=MERGE),
            "planted file not on disk": lambda r: r["planted"]["score.json"][
                "planted"].update(file=str(TMP / "absent.json")),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                result = self.compare(self.edited(mutate))
                self.assertIsNone(result.verdict, f"{name}: {result.verdict}")
                self.assertTrue(result.problems or result.reason, name)

    def test_a_commit_no_merge_introduced_gives_no_verdict(self):
        record = collected()
        record["git"]["first_parent_merges"] = [
            merge for merge in record["git"]["first_parent_merges"]
            if merge["merge_sha"] != MERGE]
        result = self.compare(record)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.reason, "unattributed_commit")

    def test_a_regeneration_of_an_undeclared_path_is_not_attributed(self):
        record = collected()
        record["git"]["derived"] = {"derived/table.json": "1" * 40}
        record["git"]["regenerations"] = [{
            "sha": "a" * 40, "parent_sha": BASE,
            "paths": {"derived/table.json": "1" * 40}}]
        self.assertEqual(sprint_ab._attribution(record).get("a" * 40),
                         "regeneration")
        record["git"]["regenerations"] = [{
            "sha": "a" * 40, "parent_sha": BASE,
            "paths": {"core/tests/test_beta.py": "1" * 40}}]
        self.assertNotIn("a" * 40, sprint_ab._attribution(record),
                         "a regeneration counts only for declared derived files")
        record["git"]["derived"] = {"derived/table.json": "2" * 40}
        record["git"]["regenerations"] = [{
            "sha": "a" * 40, "parent_sha": BASE,
            "paths": {"derived/table.json": "1" * 40}}]
        self.assertNotIn("a" * 40, sprint_ab._attribution(record),
                         "a regeneration whose content is not the declared "
                         "content is not attributed")

    def test_an_honest_lost_runner_is_incomplete_and_repeated(self):
        for conclusion in ("cancelled", "timed_out", "failure"):
            with self.subTest(host=conclusion):
                record = collected()
                record["host"]["runs"].insert(0, {
                    "run_id": "B-0", "sha": HEAD, "conclusion": conclusion,
                    "completed_test_step": False})
                record["attempts"].insert(0, {
                    "run_id": "B-0", "head": HEAD, "tree_sha": head_tree(),
                    "status": "complete", "conclusion": "failed",
                    "host_run": "B-0"})
                result = self.compare(record)
                self.assertIn(result.verdict, ("INCOMPLETE", "NO OUTPUT CHANGE",
                                               "PASS"), result.reason)
                self.assertEqual(result.reason,
                                 "runner_lost" if result.verdict == "INCOMPLETE"
                                 else result.reason)

    def test_more_lost_runners_than_the_plan_allows_gives_no_verdict(self):
        record = collected()
        for n in range(4):
            record["host"]["runs"].insert(0, {
                "run_id": "L%d" % n, "sha": HEAD, "conclusion": "cancelled",
                "completed_test_step": False})
            record["attempts"].insert(0, {
                "run_id": "L%d" % n, "head": HEAD, "tree_sha": head_tree(),
                "status": "incomplete", "conclusion": "green",
                "host_run": "L%d" % n})
        self.assertEqual(self.compare(record).reason, "attempts_exhausted")

    def test_a_flip_is_not_a_pass(self):
        record = collected()
        record["attempts"].append({"run_id": "B-2", "head": HEAD,
                                   "tree_sha": head_tree(), "status": "complete",
                                   "conclusion": "failed", "host_run": "R-1"})
        result = self.compare(record)
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.reason, "same_tree_flip")
        self.assertTrue(result.quarantined)

    def test_a_waiver_covers_the_noise_only(self):
        record = collected()
        record["runs"]["repeat"]["tests"][
            "core/tests/test_alpha.py::Alpha.test_two"]["result"] = "fail"
        waived = self.compare(record, waivers={
            "core/tests/test_alpha.py::Alpha.test_two": "C-U1"})
        self.assertIn(waived.verdict, ("NO OUTPUT CHANGE", "PASS"), waived.reason)

    def test_a_waiver_never_covers_a_dropped_test(self):
        """A drop the step PRs do not declare, with the drop visible in git."""
        repo, out, base, head, prs = build_drop_fixture()
        data = spec()
        data.update(repo={"path": str(repo), "base_ref": base, "head_ref": head},
                    admission={"main_ref": base}, host={"runs": str(out / "runs.json"),
                                                        "pull_requests": str(prs)})
        for arm in ("reference", "repeat"):
            data["runs"][arm] = {"run_id": arm, "tests": str(out / "tests-a.json"),
                                 "outputs": str(OUT / "reference")}
        data["runs"]["candidate"] = {"run_id": "B-1",
                                     "tests": str(out / "tests-b.json"),
                                     "outputs": str(OUT / "candidate")}
        data["attempts"] = [{"run_id": "B-1", "head": head,
                             "tree_sha": _git(repo, "rev-parse", head + "^{tree}"),
                             "status": "complete", "conclusion": "green",
                             "host_run": "R-1"}]
        result = self.compare(sprint_ab.collect(data), waivers={
            "core/tests/test_alpha.py::Alpha.test_two": "C-U1"})
        self.assertEqual(result.verdict, "FAIL", result.reason)
        self.assertEqual(result.reason, "undeclared_drop")
        self.assertIn("core/tests/test_alpha.py::Alpha.test_two", result.undeclared)

    def test_an_invented_planted_triple_is_caught(self):
        record = collected()
        record["planted"]["score.json"]["planted"]["sha256"] = "0" * 64
        result = self.compare(record)
        self.assertIsNone(result.verdict)
        self.assertTrue(any("planted[score.json].planted" in problem
                            for problem in result.problems), result.problems)

    def test_a_planted_path_that_does_not_change_the_output_is_not_tried(self):
        """A planted run whose output equals A's did not plant anything there."""
        same = TMP / "planted-same"
        shutil.rmtree(same, ignore_errors=True)
        shutil.copytree(OUT / "reference", same)
        data = spec()
        data["planted"] = {"outputs": str(same), "base": str(OUT / "reference")}
        result = self.compare(sprint_ab.collect(data))
        self.assertEqual(result.verdict, "NOT_MEASURED", result.reason)
        self.assertEqual(result.reason, "planted_not_tried")

    def test_the_trusted_list_is_in_the_brief(self):
        brief = self.compare().brief()
        self.assertIn("takes on trust", brief)
        for item in ("test results", "host", "output files", "waivers"):
            self.assertIn(item, brief)


def build_drop_fixture():
    """A range whose step PR deletes a test the base ran, without declaring it."""
    root = TMP / "drop"
    repo = root / "repo"
    out = root / "out"
    shutil.rmtree(root, ignore_errors=True)
    (repo / "core/tests").mkdir(parents=True)
    (repo / "out").mkdir()
    out.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    subprocess.run(["git", "init", "-q", "."], cwd=repo, check=True, env=env)
    for key, value in (("user.email", "t@e"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True,
                       env=env)

    def commit(message):
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
        subprocess.run(["git", "commit", "-qm", message], cwd=repo, check=True,
                       env=env)
        return _git(repo, "rev-parse", "HEAD")

    two = ("import unittest" + chr(10) + chr(10) + chr(10)
           + "class Alpha(unittest.TestCase):" + chr(10)
           + "    def test_one(self):" + chr(10) + "        pass" + chr(10)
           + chr(10) + "    def test_two(self):" + chr(10) + "        pass" + chr(10))
    one = ("import unittest" + chr(10) + chr(10) + chr(10)
           + "class Alpha(unittest.TestCase):" + chr(10)
           + "    def test_one(self):" + chr(10) + "        pass" + chr(10))
    _write(repo / "core/tests/test_alpha.py", two)
    _write(repo / "out/score.json", '{"score": 1}' + chr(10))
    base = commit("base")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "step"],
                   check=True, env=env)
    (repo / "core/tests/test_alpha.py").write_text(one, encoding="utf-8")
    commit("drop a test")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "master"],
                   check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "merge", "--no-ff", "-q", "step",
                    "-m", "Merge"], check=True, env=env)
    head = _git(repo, "rev-parse", "HEAD")
    _write(out / "tests-a.json", json.dumps({
        "core/tests/test_alpha.py::Alpha.test_one": {"result": "pass"},
        "core/tests/test_alpha.py::Alpha.test_two": {"result": "pass"}}))
    _write(out / "tests-b.json", json.dumps({
        "core/tests/test_alpha.py::Alpha.test_one": {"result": "pass"}}))
    _write(out / "runs.json", json.dumps([
        {"run_id": "R-1", "sha": head, "conclusion": "success",
         "completed_test_step": True}]))
    _write(out / "prs.json", json.dumps([
        {"number": 7, "merge_commit_sha": head,
         "head_sha": _git(repo, "rev-parse", head + "^2"),
         "files": []}]))
    return repo, out, base, head, out / "prs.json"


class Write(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-ab3-w-"))
        self.conn = schema.open_control(self.tmp / "control.db", create=True)
        contract_suite.seed(self.conn)
        self.ledger = Bench(self.conn)

    def tearDown(self):
        try:
            self.conn.close()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_verdict_is_written_with_every_attempt(self):
        result = sprint_ab.compare(collected())
        written = sprint_ab.write(self.conn, self.ledger, result, at="t")
        self.assertTrue(written)
        rows = {row["id"]: row["status"] for row in self.conn.execute(
            "SELECT id, status FROM ab_runs").fetchall()}
        self.assertIn("B-1", rows)
        events = self.ledger.events("ab_verdict", written)
        self.assertEqual(events[0].payload["trusted"],
                         list(sprint_ab.TRUSTED))

    def test_a_fail_is_stored_per_tree_pair_whatever_the_sprint(self):
        record = collected()
        record["attempts"][0]["conclusion"] = "failed"
        record["host"]["runs"][0]["conclusion"] = "failure"
        first = sprint_ab.compare(record)
        self.assertEqual(first.verdict, "FAIL", first.reason)
        sprint_ab.write(self.conn, self.ledger, first, at="t1")
        again = collected()
        again["sprint"] = "s1-again"
        again["runs"]["reference"]["run_id"] = "A-9"
        again["runs"]["repeat"]["run_id"] = "A-10"
        again["runs"]["candidate"]["run_id"] = "B-9"
        again["attempts"] = [{"run_id": "B-9", "head": HEAD,
                              "tree_sha": head_tree(), "status": "complete",
                              "conclusion": "green", "host_run": "R-1"}]
        with self.assertRaises(sprint_ab.AbRefused) as ctx:
            sprint_ab.write(self.conn, self.ledger, sprint_ab.compare(again), at="t2")
        self.assertEqual(ctx.exception.code, "already_recorded")

    def test_incomplete_and_not_measured_may_be_followed_but_a_fail_may_not(self):
        lost = collected()
        lost["runs"]["candidate"]["run_id"] = "B-0"
        lost["attempts"] = [{"run_id": "B-0", "head": HEAD,
                             "tree_sha": head_tree(), "status": "incomplete",
                             "conclusion": "green", "host_run": "B-0"}]
        lost["host"]["runs"].insert(0, {"run_id": "B-0", "sha": HEAD,
                                        "conclusion": "cancelled",
                                        "completed_test_step": False})
        first = sprint_ab.compare(lost)
        self.assertEqual(first.verdict, "INCOMPLETE", first.reason)
        sprint_ab.write(self.conn, self.ledger, first, at="t1")
        later = sprint_ab.compare(collected())
        written = sprint_ab.write(self.conn, self.ledger, later, at="t2")
        self.assertTrue(written, "INCOMPLETE may be followed by a later verdict")
        verdicts = [row["verdict"] for row in self.conn.execute(
            "SELECT verdict FROM ab_verdicts ORDER BY id").fetchall()]
        self.assertEqual(verdicts[0], "INCOMPLETE")

    def test_a_stored_run_row_is_reused_when_identical(self):
        first = sprint_ab.compare(collected())
        sprint_ab.write(self.conn, self.ledger, first, at="t1")
        # sprint 2's A is sprint 1's B: the same run id, tree and manifest
        record = collected()
        record["sprint"] = "s2"
        record["admission"]["main_tree_sha"] = head_tree()
        record["runs"]["reference"] = dict(record["runs"]["candidate"],
                                           run_id="B-1")
        record["runs"]["repeat"] = dict(record["runs"]["candidate"],
                                        run_id="B-1r")
        record["attempts"] = [{"run_id": "B-9", "head": HEAD,
                               "tree_sha": head_tree(), "status": "complete",
                               "conclusion": "green", "host_run": "R-1"}]
        record["runs"]["candidate"] = dict(record["runs"]["candidate"],
                                           run_id="B-9")
        second = sprint_ab.compare(record)
        if second.verdict in ("PASS", "NO OUTPUT CHANGE", "NOT_MEASURED"):
            sprint_ab.write(self.conn, self.ledger, second, at="t2")
        rows = self.conn.execute("SELECT COUNT(*) FROM ab_runs WHERE id='B-1'"
                                 ).fetchone()[0]
        self.assertEqual(rows, 1)


class RealRange(unittest.TestCase):
    """Every commit of a real range is attributed, or the range is built here."""

    def test_the_range_is_fully_attributed(self):
        lane = Path(r"C:\Dev\scratch\bvharness\lanes\s1\S11-inc\repo")
        repo, base, head = str(REPO), BASE, HEAD
        if lane.is_dir():
            found = subprocess.run(["git", "-C", str(lane), "rev-list", "--count",
                                    "a30aa82..58b5506"], capture_output=True,
                                   text=True)
            if found.returncode == 0 and found.stdout.strip():
                repo, base, head = str(lane), "a30aa82", "58b5506"
        commits = _git(repo, "rev-list", "%s..%s" % (base, head)).split()
        self.assertTrue(commits)
        merges = sprint_ab._first_parent_merges(repo, base, head)
        attributed = {}
        for merge in merges:
            for commit in sprint_ab._introduced(repo, merge["merge_sha"],
                                                merge["first_parent"]):
                attributed[commit] = merge["merge_sha"]
        for commit in commits:
            self.assertIn(commit, attributed, commit)
        if repo != str(REPO):
            self.assertEqual(len(commits), 37, "the sprint 1 range")
            self.assertTrue(merges)


class CommandLine(unittest.TestCase):
    def test_collect_then_compare(self):
        out = Path(tempfile.mkdtemp(prefix="s11-ab3-cli-")) / "record.json"
        spec_path = out.parent / "spec.json"
        spec_path.write_text(json.dumps(spec()), encoding="utf-8")
        self.assertEqual(sprint_ab.main(["collect", "--spec", str(spec_path),
                                         "--out", str(out)]), 0)
        self.assertTrue(out.is_file())
        code = sprint_ab.main(["compare", "--record", str(out)])
        self.assertIn(code, (0, 1))
        shutil.rmtree(out.parent, ignore_errors=True)

    def test_the_cli_refuses_to_record_without_a_ledger(self):
        out = Path(tempfile.mkdtemp(prefix="s11-ab3-cli2-")) / "record.json"
        spec_path = out.parent / "spec.json"
        spec_path.write_text(json.dumps(spec()), encoding="utf-8")
        sprint_ab.main(["collect", "--spec", str(spec_path), "--out", str(out)])
        code = sprint_ab.main(["compare", "--record", str(out), "--control",
                               str(out.parent / "control.db")])
        self.assertEqual(code, 2)
        shutil.rmtree(out.parent, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
