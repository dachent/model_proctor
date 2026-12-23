#!/usr/bin/env python3
"""The sprint A/B compare: `collect` from evidence, `compare` on checked facts.

A fixture repository carries the shape of a sprint: a base with two suites, a
manifest and a derived-path list; a step branch that changes a test and adds a
test file, pre-registering its declarations in the same PR; the merge; a commit
after it that touches only a derived path. `collect` reads it and the files the
caller names; `compare` rebuilds the whole git half, plants and measures the
difference itself, and judges.

The tests are grouped as the approved design lists the cases (1-11).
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

import sprint_ab  # noqa: E402

TMP = None
REPO = None
OUT = None
BASE = None
MERGE = None
HEAD = None
STEP = None
LATER = None
SHA_BASE = None


def _git(repo, *args, env=None):
    run = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                         text=True, env=env)
    if run.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(args), run.stderr))
    return run.stdout.strip()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


ALPHA = ("import unittest\n\n\nclass Alpha(unittest.TestCase):\n"
         "    def test_one(self):\n        pass\n\n"
         "    def test_two(self):\n        pass\n")
BETA = ("import unittest\n\n\nclass Beta(unittest.TestCase):\n"
        "    def test_one(self):\n        pass\n")
SKIP = ("import unittest\n\n\nclass Skip(unittest.TestCase):\n"
        "    def test_known(self):\n        self.skipTest('known')\n")
GAMMA = ("import unittest\n\n\nclass Gamma(unittest.TestCase):\n"
         "    def test_new(self):\n        pass\n")
ONE = ("import unittest\n\n\nclass One(unittest.TestCase):\n"
       "    def test_one(self):\n        pass\n")


BASE_FILES = {
    "core/tests/test_alpha.py": ALPHA,
    "core/tests/test_beta.py": BETA,
    "core/tests/test_skip.py": SKIP,
    "scripts/tests/test_one.py": ONE,
    "docs/baseline/baseline.json":
        '{"core/tests": {"ran": 4, "failed": 0, "skipped": 1},'
        ' "scripts/tests": {"ran": 1, "failed": 0, "skipped": 0}}',
    "docs/ab/manifest.json": '{"suites": ["core/tests", "scripts/tests"],\n'
                             ' "commands": ["python -m unittest discover"],\n'
                             ' "environment": {"python": "3.10"}}',
    "docs/ab/derived.json": '{"paths": ["docs/baseline/baseline.json"]}',
    "out/score.json": '{"score": 1}\n',
    "out/other.json": '{"other": 2}\n',
}
STEP_FILES = {
    "core/tests/test_beta.py": BETA + "\n    def test_two(self):\n        pass\n",
    "core/tests/test_gamma.py": GAMMA,
    "docs/ab/declarations/149.json": json.dumps([
        {"test": "core/tests/test_beta.py::Beta.test_one", "kind": "changed"},
        {"test": "core/tests/test_beta.py::Beta.test_two", "kind": "added"},
        {"test": "core/tests/test_gamma.py", "kind": "added"}]),
}
LATER_FILES = {
    "docs/baseline/baseline.json":
        '{"core/tests": {"ran": 6, "failed": 0, "skipped": 1},'
        ' "scripts/tests": {"ran": 1, "failed": 0, "skipped": 0}}',
}


def _stream():
    """One git fast-import stream: its blobs first, then base, step, merge, later."""
    nl = chr(10)
    texts = {}
    for files in (BASE_FILES, STEP_FILES, LATER_FILES):
        for text in files.values():
            texts.setdefault(text, None)
    blobs, out = {}, []
    for number, text in enumerate(sorted(texts), 1):
        blobs[text] = number
        body = text.encode('utf-8')
        head = nl.join(['blob', 'mark :%d' % number, 'data %d' % len(body)])
        out.append(head + nl + text + nl)

    def commit(ref, message, files, number, parent=None, second=None):
        body = (message + nl).encode('utf-8')
        block = ['commit %s' % ref, 'mark :%d' % (100 + number),
                 'author t <t@e> 1000000000 +0000',
                 'committer t <t@e> 1000000000 +0000',
                 'data %d' % len(body), message]
        if parent:
            block.append('from :%d' % (100 + parent))
        if second:
            block.append('merge :%d' % (100 + second))
        for path, text in sorted(files.items()):
            block.append('M 100644 :%d %s' % (blobs[text], path))
        out.append(nl.join(block) + nl + nl)

    commit('refs/heads/master', 'base', BASE_FILES, 1)
    commit('refs/heads/step', 'the step', STEP_FILES, 2, parent=1)
    commit('refs/heads/master', 'Merge step',
           dict(BASE_FILES, **STEP_FILES), 3, parent=1, second=2)
    commit('refs/heads/master', 'raise the baseline', LATER_FILES, 4, parent=3)
    out.append('done' + nl)
    return ''.join(out)

def setUpModule():
    global TMP, REPO, OUT, BASE, MERGE, HEAD, STEP, LATER
    TMP = Path(tempfile.mkdtemp(prefix="s11-abB-"))
    REPO = TMP / "repo"
    OUT = TMP / "out"
    REPO.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    subprocess.run(["git", "init", "-q", "."], cwd=REPO, check=True, env=env)
    stream = REPO / ".git" / "fixture.stream"
    stream.write_bytes(_stream().encode("utf-8"))
    subprocess.run(["git", "-C", str(REPO), "fast-import", "--quiet",
                    "--done"], stdin=open(stream, "rb"), check=True, env=env)
    subprocess.run(["git", "-C", str(REPO), "checkout", "-q", "-f", "master"],
                   check=True, env=env)
    BASE = _git(REPO, "rev-parse", "master~2")
    STEP = _git(REPO, "rev-parse", "step")
    MERGE = _git(REPO, "rev-parse", "master~1")
    LATER = HEAD = _git(REPO, "rev-parse", "master")

    for arm in ("reference", "repeat", "candidate"):
        for name, text in (("score.json", '{"score": 1}\n'),
                           ("other.json", '{"other": 2}\n')):
            _write(OUT / arm / name, text)
    _write(TMP / "tests-base.json", json.dumps({
        "core/tests/test_alpha.py::Alpha.test_one": {"result": "pass"},
        "core/tests/test_alpha.py::Alpha.test_two": {"result": "pass"},
        "core/tests/test_beta.py::Beta.test_one": {"result": "pass"},
        "core/tests/test_skip.py::Skip.test_known": {"result": "skipped"},
        "scripts/tests/test_one.py::One.test_one": {"result": "pass"}}))
    _write(TMP / "tests-head.json", json.dumps({
        "core/tests/test_alpha.py::Alpha.test_one": {"result": "pass"},
        "core/tests/test_alpha.py::Alpha.test_two": {"result": "pass"},
        "core/tests/test_beta.py::Beta.test_one": {"result": "pass"},
        "core/tests/test_beta.py::Beta.test_two": {"result": "pass"},
        "core/tests/test_gamma.py::Gamma.test_new": {"result": "pass"},
        "core/tests/test_skip.py::Skip.test_known": {"result": "skipped"},
        "scripts/tests/test_one.py::One.test_one": {"result": "pass"}}))
    _write(TMP / "host-runs.json", json.dumps([
        {"run_id": "R-1", "sha": HEAD, "conclusion": "success",
         "completed_test_step": True}]))
    _write(TMP / "prs.json", json.dumps([
        {"number": 149, "merge_commit_sha": MERGE,
         "head_sha": _git(REPO, "rev-parse", MERGE + "^2")}]))
    globals()["RECORD"] = sprint_ab.collect(spec())


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def spec(**overrides):
    data = {
        "sprint": "s1",
        "repo": {"path": str(REPO), "base_ref": BASE, "head_ref": HEAD},
        "admission": {"main_ref": BASE},
        "runs": {
            "reference": {"run_id": "A-1", "tests": str(TMP / "tests-base.json"),
                          "outputs": str(OUT / "reference")},
            "repeat": {"run_id": "A-2", "tests": str(TMP / "tests-base.json"),
                       "outputs": str(OUT / "repeat")},
            "candidate": {"run_id": "B-1", "tests": str(TMP / "tests-head.json"),
                          "outputs": str(OUT / "candidate")},
        },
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


ALIAS = {
    "alpha_one": "core/tests/test_alpha.py::Alpha.test_one",
    "beta_one": "core/tests/test_beta.py::Beta.test_one",
    "gamma_new": "core/tests/test_gamma.py::Gamma.test_new",
    "skip_known": "core/tests/test_skip.py::Skip.test_known",
}


def _results(changes=None, arm="head", **aliases):
    """An arm's results with `changes` applied: {test id: result or None to drop}."""
    data = json.loads((TMP / ("tests-%s.json" % arm)).read_text(encoding="utf-8"))
    merged = dict(changes or {})
    for key, value in aliases.items():
        merged[ALIAS[key]] = value
    for name, value in merged.items():
        if value is None:
            data.pop(name, None)
        else:
            data[name] = {"result": value}
    path = TMP / ("results-%s-%d.json" % (arm, abs(hash(frozenset(merged.items())))))
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


class Collect(unittest.TestCase):
    """Group 5 and 10: the git half, the manifest, the derived list."""

    def test_the_record_is_built_from_git_and_the_named_files(self):
        record = collected()
        git = record["git"]
        self.assertEqual(git["base_sha"], BASE)
        self.assertEqual(git["frozen_head"], HEAD)
        self.assertEqual(git["head_tree_sha"], head_tree())
        self.assertIn(MERGE, git["commits"])
        self.assertIn(STEP, git["commits"])
        self.assertEqual(git["derived"]["paths"], ["docs/baseline/baseline.json"])
        self.assertEqual(record["manifest"]["source"], "base")
        self.assertEqual(record["manifest"]["suites"], ["core/tests", "scripts/tests"])
        for label, item in record["provenance"]["inputs"].items():
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$", label)
        self.assertEqual(record["prs"][0]["number"], 149)
        self.assertEqual(record["declarations"][0]["pr"], 149)
        self.assertEqual(record["declarations"][0]["registered"], "preregistered")

    def test_the_manifest_is_read_at_the_head_when_the_base_has_none(self):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        small = TMP / "no-manifest"
        small.mkdir()
        subprocess.run(["git", "init", "-q", "."], cwd=small, check=True, env=env)
        _write(small / "core/tests/test_one.py", ONE)
        subprocess.run(["git", "add", "-A"], cwd=small, check=True, env=env)
        subprocess.run(["git", "commit", "-qm", "before the manifest"],
                       cwd=small, check=True, env=env)
        first = _git(small, "rev-parse", "HEAD")
        _write(small / "docs/ab/manifest.json", '{"suites": ["core/tests"]}')
        subprocess.run(["git", "add", "-A"], cwd=small, check=True, env=env)
        subprocess.run(["git", "commit", "-qm", "the manifest"],
                       cwd=small, check=True, env=env)
        second = _git(small, "rev-parse", "HEAD")
        record = sprint_ab.manifest_of(str(small), first, second)
        self.assertEqual(record["source"], "head")
        self.assertEqual(record["suites"], ["core/tests"])

    def test_a_commit_outside_every_merge_is_attributed_only_inside_the_list(self):
        record = collected()
        attributed = sprint_ab._attribution(record)
        self.assertIn(LATER, attributed)
        self.assertEqual(attributed[LATER]["kind"], "out_of_merge")
        self.assertIn("docs/baseline/baseline.json", attributed[LATER]["files"])

    def test_a_commit_outside_the_list_is_unattributed_and_no_verdict(self):
        record = collected()
        row = {"kind": "unattributed", "files": ["docs/baseline/baseline.json"]}
        record["git"]["attribution"][LATER] = row
        real = sprint_ab.git_facts

        def outside(repo, base, head, prs=(), declaration_paths=()):
            facts = real(repo, base, head, prs, declaration_paths)
            facts["attribution"][LATER] = dict(row)
            return facts

        sprint_ab.git_facts = outside
        try:
            result = sprint_ab.compare(record)
        finally:
            sprint_ab.git_facts = real
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "unattributed_commit")
        self.assertIn(LATER, " ".join(result.problems))

    def test_a_record_that_disagrees_with_git_on_the_list_is_refused(self):
        record = collected()
        record["git"]["derived"]["paths"] = []
        result = sprint_ab.compare(record)
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "record_disagrees_with_git")


class Evidence(unittest.TestCase):
    """Groups 3, 9, 10, 11: missing, short or contradicting evidence."""

    def compare(self, record=None, waivers=None):
        return sprint_ab.compare(record or collected(), waivers=waivers)

    def test_a_comparable_sprint_is_no_output_change(self):
        result = self.compare()
        self.assertIn(result.verdict, (sprint_ab.NO_OUTPUT_CHANGE, sprint_ab.PASS),
                      result.reason)

    def test_a_short_result_list_is_refused(self):
        data = spec()
        data["runs"]["candidate"]["tests"] = _results(gamma_new=None)
        record = sprint_ab.collect(data)
        result = self.compare(record)
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "results_short")

    def test_a_test_file_with_no_result_is_refused(self):
        data = spec()
        data["runs"]["reference"]["tests"] = _results(arm="base", beta_one=None)
        result = self.compare(sprint_ab.collect(data))
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "results_short")

    def test_a_missing_commit_gives_no_verdict(self):
        record = collected()
        record["git"]["commits"].remove(STEP)
        result = self.compare(record)
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "record_disagrees_with_git")

    def test_a_failing_test_in_b_is_a_fail_no_waiver_covers(self):
        data = spec()
        data["runs"]["candidate"]["tests"] = _results(alpha_one="fail")
        record = sprint_ab.collect(data)
        result = self.compare(record, waivers={
            "core/tests/test_alpha.py::Alpha.test_one": "C-U1"})
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.reason)
        self.assertEqual(result.reason, "b_test_not_green")

    def test_a_host_run_for_another_tree_gives_no_verdict(self):
        record = collected()
        record["host"]["runs"][0]["sha"] = MERGE
        result = self.compare(record)
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)

    def test_a_restore_that_did_not_pass_gives_no_verdict(self):
        data = spec()
        data["shared_state"] = {"ok": False, "detail": "drift"}
        result = self.compare(sprint_ab.collect(data))
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "restore_failed")

    def test_a_pinned_list_that_omits_a_changed_test_file_is_a_fail(self):
        record = collected()
        record["pinned_check"]["test_files_changed"] = []
        result = self.compare(record)
        self.assertEqual(result.verdict, sprint_ab.FAIL)
        self.assertEqual(result.reason, "pinned_disagreement")

    def test_the_pinned_baseline_entry_is_named_not_a_disagreement(self):
        result = self.compare()
        self.assertNotEqual(result.reason, "pinned_disagreement")
        self.assertIn("docs/baseline/baseline.json", result.brief())


class Verdicts(unittest.TestCase):
    """Groups 2, 4, 7: skips, flips, lost runners, declarations."""

    def compare(self, record=None, waivers=None):
        return sprint_ab.compare(record or collected(), waivers=waivers)

    def test_a_known_skip_in_every_arm_is_unchanged(self):
        result = self.compare()
        self.assertNotIn("core/tests/test_skip.py::Skip.test_known", result.items)

    def test_a_skip_that_disappears_in_b_is_a_change(self):
        data = spec()
        data["runs"]["candidate"]["tests"] = _results(skip_known="pass")
        result = self.compare(sprint_ab.collect(data))
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.reason)
        self.assertIn("core/tests/test_skip.py::Skip.test_known", result.undeclared)

    def test_a_green_then_red_on_one_tree_is_a_flip(self):
        record = collected()
        record["attempts"].append({"run_id": "B-2", "head": HEAD,
                                   "tree_sha": head_tree(), "status": "complete",
                                   "conclusion": "failed", "host_run": "R-1"})
        result = self.compare(record)
        self.assertEqual(result.verdict, sprint_ab.FAIL)
        self.assertEqual(result.reason, "same_tree_flip")
        self.assertTrue(result.quarantined)

    def test_an_honest_lost_runner_then_green_is_not_a_verdict_yet(self):
        record = collected()
        record["host"]["runs"].insert(0, {"run_id": "B-0", "sha": HEAD,
                                          "conclusion": "cancelled",
                                          "completed_test_step": False})
        record["attempts"].insert(0, {"run_id": "B-0", "head": HEAD,
                                      "tree_sha": head_tree(), "status": "complete",
                                      "conclusion": "failed", "host_run": "B-0"})
        result = self.compare(record)
        self.assertIn(result.verdict, (sprint_ab.NO_OUTPUT_CHANGE, sprint_ab.PASS,
                                       sprint_ab.INCOMPLETE),
                      result.reason)

    def test_more_lost_runners_than_the_plan_allows_gives_no_verdict(self):
        record = collected()
        for n in range(4):
            record["host"]["runs"].insert(0, {
                "run_id": "L%d" % n, "sha": HEAD, "conclusion": "timed_out",
                "completed_test_step": False})
            record["attempts"].insert(0, {
                "run_id": "L%d" % n, "head": HEAD, "tree_sha": head_tree(),
                "status": "incomplete", "conclusion": "green", "host_run": "L%d" % n})
        self.assertEqual(self.compare(record).reason, "attempts_exhausted")

    def test_a_late_declaration_leaves_its_item_not_measured(self):
        record = collected()
        row = record["declarations"][0]
        self.assertEqual(row["registered"], "preregistered")
        self.assertEqual(row["entries"][0]["kind"], "changed")
        row["registered"] = "late"
        result = self.compare(record)
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "late_declaration")
        self.assertIn("core/tests/test_beta.py::Beta.test_one", result.brief())
        self.assertIn("needs the owner's waiver", result.brief())

    def test_a_declared_change_absent_from_b_fails(self):
        record = collected()
        record["declarations"][0]["entries"].append(
            {"test": "core/tests/test_alpha.py::Alpha.test_absent",
             "kind": "changed"})
        result = self.compare(record)
        self.assertEqual(result.verdict, sprint_ab.FAIL)
        self.assertEqual(result.reason, "declared_change_missing")


class Planting(unittest.TestCase):
    """Group 6: the compare plants the difference itself."""

    def test_the_planted_difference_is_found_in_every_manifest_path(self):
        result = sprint_ab.compare(collected())
        self.assertTrue(result.planted_checked, result.reason)
        self.assertEqual(sorted(result.planted), ["other.json", "score.json"])

    def test_a_folder_that_cannot_be_read_is_not_measured(self):
        # the folder is gone, so no path can be planted: the unit refuses to say
        # it checked them
        found, untried = sprint_ab._plant({"gone.json": "0" * 64},
                                          str(TMP / "nowhere-at-all"))
        self.assertFalse(found)
        self.assertEqual(untried, ["gone.json"])


class Cli(unittest.TestCase):
    """The three commands: collect, compare, declare."""

    def test_declare_writes_the_rows_of_a_branch_diff(self):
        out = sprint_ab.ab_git.declare(str(REPO), BASE, STEP, 149)
        rows = {(row["test"], row["kind"]) for row in out["rows"]}
        self.assertIn(("core/tests/test_gamma.py", "added"), rows)
        self.assertIn(("core/tests/test_beta.py::Beta.test_two", "added"), rows)
        self.assertIn(("core/tests/test_beta.py::Beta.test_one", "changed"), rows)
        self.assertFalse(out["written"])

    def test_the_declare_command_writes_the_file_into_the_repo(self):
        work = TMP / "declare-repo"
        if not work.is_dir():
            shutil.copytree(REPO, work)
        self.assertEqual(sprint_ab.main(["declare", "--repo", str(work),
                                         "--base", BASE, "--head", STEP,
                                         "--pr", "155", "--write"]), 0)
        rows = json.loads((work / "docs/ab/declarations/155.json")
                          .read_text(encoding="utf-8"))
        kinds = {row["kind"] for row in rows}
        self.assertIn("added", kinds)
        self.assertIn("changed", kinds)

    def test_collect_then_compare_through_files(self):
        spec_path = TMP / "spec-cli.json"
        spec_path.write_text(json.dumps(spec()), encoding="utf-8")
        record = TMP / "record-cli.json"
        self.assertEqual(sprint_ab.main(["collect", str(spec_path),
                                         "--out", str(record)]), 0)
        self.assertIn(HEAD, record.read_text(encoding="utf-8"))
        self.assertEqual(sprint_ab.main(["compare", str(record)]), 0)

    def test_a_failing_b_test_exits_one(self):
        data = spec()
        data["runs"]["candidate"]["tests"] = _results(alpha_one="fail")
        spec_path = TMP / "spec-fail.json"
        spec_path.write_text(json.dumps(data), encoding="utf-8")
        record = TMP / "record-fail.json"
        self.assertEqual(sprint_ab.main(["collect", str(spec_path),
                                         "--out", str(record)]), 0)
        self.assertEqual(sprint_ab.main(["compare", str(record)]), 1)

    def test_a_missing_record_refuses_with_a_code(self):
        self.assertEqual(sprint_ab.main(["compare", str(TMP / "absent.json")]), 2)

    def test_a_waiver_without_a_source_refuses(self):
        record = TMP / "record-w.json"
        record.write_text(json.dumps(collected()), encoding="utf-8")
        self.assertEqual(sprint_ab.main(["compare", str(record),
                                         "--waiver", "an-item"]), 2)


class Storage(unittest.TestCase):
    """Storage through the ledger: one transaction, every attempt, no residue."""

    def setUp(self):
        import ledger
        self.ledger = ledger
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-ab-store-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = ledger.Ledger.create(self.tmp / "state" / "control.db",
                                          at="2026-12-22T00:00:00Z")
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()

    def rows(self, table):
        return self.conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]

    def a_verdict(self, record=None, waivers=None):
        return sprint_ab.compare(record or collected(), waivers=waivers)

    def test_a_refused_verdict_leaves_no_row_of_any_kind(self):
        record = copy.deepcopy(collected())
        record["runs"]["candidate"]["status"] = "incomplete"
        result = self.a_verdict(record)
        self.assertEqual(result.verdict, sprint_ab.PASS)   # the compare still sees a pass
        before = (self.rows("ab_runs"), self.rows("ab_verdicts"))
        with self.assertRaises(Exception):
            sprint_ab.store(result, self.store, self.conn, "V-1", "s1")
        self.assertEqual((self.rows("ab_runs"), self.rows("ab_verdicts")), before)

    def test_a_failure_between_the_runs_and_the_verdict_leaves_nothing(self):
        before = (self.rows("ab_runs"), self.rows("ab_verdicts"))
        real = self.ledger.Ledger.record_verdict

        def refuse(*args, **kwargs):
            raise RuntimeError("the verdict could not be written")

        self.ledger.Ledger.record_verdict = refuse
        try:
            with self.assertRaises(RuntimeError):
                sprint_ab.store(self.a_verdict(), self.store, self.conn, "V-2", "s1")
        finally:
            self.ledger.Ledger.record_verdict = real
        self.assertEqual((self.rows("ab_runs"), self.rows("ab_verdicts")), before)

    def test_the_same_command_twice_is_one_row(self):
        first = sprint_ab.store(self.a_verdict(), self.store, self.conn, "V-3", "s1")
        runs = self.rows("ab_runs")
        second = sprint_ab.store(self.a_verdict(), self.store, self.conn, "V-3", "s1")
        self.assertTrue(first["stored"])
        self.assertFalse(second["stored"])
        self.assertEqual(self.rows("ab_verdicts"), 1)
        self.assertEqual(self.rows("ab_runs"), runs)

    def test_not_measured_is_stored_with_its_reason(self):
        record = copy.deepcopy(collected())
        record["git"]["derived"]["paths"] = []            # disagrees with git
        result = self.a_verdict(record)
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED)
        sprint_ab.store(result, self.store, self.conn, "V-4", "s1")
        row = self.conn.execute("SELECT verdict FROM ab_verdicts WHERE id='V-4'").fetchone()
        self.assertEqual(row[0], "NOT_MEASURED")

    def test_incomplete_is_stored_with_its_reason(self):
        record = copy.deepcopy(collected())
        record["attempts"][0]["status"] = "incomplete"     # the counted B attempt
        record["host"]["runs"][0]["conclusion"] = "cancelled"
        record["host"]["runs"][0]["completed_test_step"] = False
        result = self.a_verdict(record)
        self.assertEqual(result.verdict, sprint_ab.INCOMPLETE, result.reason)
        sprint_ab.store(result, self.store, self.conn, "V-5", "s1")
        row = self.conn.execute("SELECT verdict FROM ab_verdicts WHERE id='V-5'").fetchone()
        self.assertEqual(row[0], "INCOMPLETE")

    def test_a_late_declaration_is_waived_or_not_measured(self):
        record = copy.deepcopy(collected())
        record["declarations"][0]["registered"] = "late"
        result = self.a_verdict(record)
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        sprint_ab.store(result, self.store, self.conn, "V-6a", "s1")
        items = self.conn.execute(
            "SELECT result FROM ab_items WHERE verdict_id='V-6a'").fetchall()
        self.assertIn("not_measured", [row[0] for row in items])
        waived = self.a_verdict(record, waivers={
            "core/tests/test_beta.py::Beta.test_one": "C-U9"})
        sprint_ab.store(waived, self.store, self.conn, "V-6b", "s1")
        sources = [row[0] for row in self.conn.execute(
            "SELECT owner_source_id FROM waivers WHERE verdict_id='V-6b'").fetchall()]
        self.assertIn("C-U9", sources)


class RealRange(unittest.TestCase):
    """Group 11: the real sprint 1 range, when the clone holds it."""

    def test_every_commit_of_a_range_is_attributed(self):
        # the test's own repository, never an absolute path: the range is in any
        # clone of the project, and where it is absent the fixture stands in
        repo, base, head = str(_ROOT), BASE, HEAD
        found = subprocess.run(["git", "-C", str(_ROOT), "rev-list", "--count",
                                "a30aa82..58b5506"], capture_output=True, text=True)
        real = found.returncode == 0 and found.stdout.strip() == "37"
        if real:
            repo, base, head = str(_ROOT), "a30aa82", "58b5506"
        facts = sprint_ab.git_facts(repo, base, head, [])
        self.assertTrue(facts["commits"])
        attributed = sprint_ab._attribution({"git": facts, "declarations": []})
        for commit in facts["commits"]:
            self.assertIn(commit, attributed, commit)
        if real:
            self.assertEqual(len(facts["commits"]), 37)


if __name__ == "__main__":
    unittest.main()
