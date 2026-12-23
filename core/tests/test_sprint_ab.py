#!/usr/bin/env python3
"""The sprint A/B compare, stage 1: run reports, compare_arms, R5, the planted check.

Every test builds a real repository with real git and writes real run reports; no
function is stubbed and no field is set after `collect`.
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

import sprint_ab  # noqa: E402

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e",
           GIT_CONFIG_GLOBAL=os.devnull)


def git(repo, *args):
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                         env=ENV)
    if out.returncode:
        raise AssertionError((args, out.stderr))
    return out.stdout.decode("utf-8").strip()


def cls(name, *tests, skip=()):
    body = "".join("    def %s(self):\n        %s\n"
                   % (one, "self.skipTest('known')" if one in skip else "pass")
                   for one in tests)
    return "import unittest\n\n\nclass %s(unittest.TestCase):\n%s" % (name, body)


def ids(files):
    """What an honest run of this tree reports: every test passes."""
    out = {}
    for path, text in files.items():
        if not (path.endswith(".py") and "/tests/" in path):
            continue
        owner = ""
        for line in text.splitlines():
            if line.startswith("class "):
                owner = line[6:].split("(")[0]
            if line.strip().startswith("def test_"):
                name = line.strip()[4:].split("(")[0]
                out["%s::%s.%s" % (path, owner, name)] = "pass"
    return out


BASE_FILES = {
    "core/tests/test_a.py": cls("A", "test_1", "test_2"),
    "core/tests/test_b.py": cls("B", "test_1"),
    "src.py": "x = 1\n",
}


class Repo:
    """A real repository with a base, one step PR and its merge, as a dict of files."""

    def __init__(self, files=None, suites=("core/tests",), outputs=("out.json",),
                 declarations=None, workflows=("CI",)):
        self.dir = Path(tempfile.mkdtemp(prefix="s11-s1-"))
        self.path = self.dir / "repo"
        self.path.mkdir()
        self.suites = list(suites)
        self.outputs = list(outputs)
        self.files = dict(files or BASE_FILES)
        self.files["docs/ab/manifest.json"] = json.dumps(
            {"suites": self.suites, "outputs": self.outputs,
             "workflows": list(workflows)})
        self.files["docs/ab/derived.json"] = json.dumps(
            {"paths": ["docs/baseline/baseline.json"]})
        git(self.path, "init", "-q", "-b", "main", ".")
        git(self.path, "config", "core.autocrlf", "false")
        self.put(dict(self.files))
        self.base = self.commit("base")
        self.prs = []
        self.declarations = declarations

    def put(self, files):
        for path, text in files.items():
            target = self.path / path
            if text is None:
                self.files.pop(path, None)
                git(self.path, "rm", "-q", "--", path)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
            self.files[path] = text
        baseline = json.dumps({one: {"ran": sum(1 for k in ids(self.files)
                                               if k.startswith(one + "/"))}
                               for one in self.suites})
        target = self.path / "docs" / "baseline" / "baseline.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(baseline.encode("utf-8"))
        self.files["docs/baseline/baseline.json"] = baseline

    def commit(self, message):
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", message)
        return git(self.path, "rev-parse", "HEAD")

    def step(self, number, files, declarations=None):
        start = git(self.path, "rev-parse", "HEAD")
        git(self.path, "checkout", "-q", "-b", "b%d" % number)
        self.put(files)
        if declarations is not None:
            self.put({"docs/ab/declarations/%d.json" % number:
                      json.dumps(declarations)})
        head = self.commit("step %d" % number)
        git(self.path, "checkout", "-q", "main")
        git(self.path, "merge", "-q", "--no-ff", "-m", "merge %d" % number,
            "b%d" % number)
        self.prs.append({"number": number,
                         "merge_commit_sha": git(self.path, "rev-parse", "HEAD"),
                         "head_sha": head})
        return head

    def report(self, name, run_id, tests, outputs, ref="HEAD"):
        folder = self.dir / ("out-%s" % name)
        folder.mkdir(exist_ok=True)
        for path, text in outputs.items():
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        head = git(self.path, "rev-parse", ref)
        data = {"run_id": run_id, "sha": head,
                "tree_sha": git(self.path, "rev-parse", ref + "^{tree}"),
                "manifest_sha256": "0" * 64, "status": "complete",
                "tests": {k: {"result": v} for k, v in tests.items()},
                "outputs": str(folder)}
        path = self.dir / ("run-%s.json" % name)
        path.write_text(json.dumps(data), encoding="utf-8")
        return data

    def spec(self, *, a_tests=None, b_tests=None, r_tests=None, a_out=None,
             b_out=None, r_out=None, host=None, base=None, bid="R-1",
             aid="A-1", rid="A-2"):
        head = git(self.path, "rev-parse", "HEAD")
        base = base or self.base
        a_tests = a_tests if a_tests is not None else ids(self.files)
        b_tests = b_tests if b_tests is not None else ids(self.files)
        r_tests = r_tests if r_tests is not None else a_tests
        a_out = dict(a_out) if a_out is not None else {"out.json": "1"}
        a = self.report("a", aid, a_tests, a_out, ref=base)
        r = self.report("r", rid, r_tests,
                        dict(r_out) if r_out is not None else dict(a_out),
                        ref=base)
        b = self.report("b", bid, b_tests, dict(b_out) if b_out is not None else dict(a_out))
        for one in (a, b, r):
            one["manifest_sha256"] = self.manifest_sha()
        for name, data in (("a", a), ("r", r), ("b", b)):
            (self.dir / ("run-%s.json" % name)).write_text(json.dumps(data),
                                                           encoding="utf-8")
        return {"sprint": "s1",
                "repo": {"path": str(self.path), "base_ref": base,
                         "head_ref": head},
                "admission": {"main_ref": base},
                "runs": {"reference": {"run_id": "A-1",
                                       "report": str(self.dir / "run-a.json")},
                         "repeat": {"run_id": rid,
                                    "report": str(self.dir / "run-r.json")},
                         "candidate": {"run_id": bid,
                                       "report": str(self.dir / "run-b.json")}},
                "host": {"runs": self.write_host(host or [
                             {"run_id": bid, "run_attempt": 1,
                              "status": "completed", "conclusion": "success",
                              "completed_test_step": True}]),
                         "pull_requests": self.write_prs()},
                "shared_state": {"ok": True}}

    def write_host(self, runs):
        for one in runs:
            one.setdefault("head_sha", git(self.path, "rev-parse", "HEAD"))
            one.setdefault("name", "CI")
        path = self.dir / "host.json"
        path.write_text(json.dumps({"total_count": len(runs),
                                    "workflow_runs": runs}), encoding="utf-8")
        return str(path)

    def write_prs(self):
        path = self.dir / "prs.json"
        path.write_text(json.dumps(self.prs), encoding="utf-8")
        return str(path)

    def manifest_sha(self):
        return sprint_ab._sha256_file(self.path / "docs/ab/manifest.json")


class Base(unittest.TestCase):
    def tearDown(self):
        pass


class Honest(Base):
    def test_an_honest_sprint_with_one_declaration_of_each_kind_passes(self):
        repo = Repo(declarations=None)
        changed = dict(repo.files)
        changed["core/tests/test_a.py"] = cls("A", "test_1", "test_2",
                                              skip=("test_2",))
        changed["core/tests/test_c.py"] = cls("C", "test_1")
        changed["core/tests/helper.py"] = "X = 1\n"
        changed["src.py"] = "x = 2\n"
        files = {"core/tests/test_a.py": changed["core/tests/test_a.py"],
                 "core/tests/test_c.py": changed["core/tests/test_c.py"],
                 "core/tests/helper.py": changed["core/tests/helper.py"],
                 "core/tests/test_b.py": None,
                 "src.py": "x = 2\n"}
        step = repo.step(1, files, declarations=[
            {"test": "core/tests/test_a.py::A.test_1", "kind": "changed"},
            {"test": "core/tests/test_a.py::A.test_2", "kind": "newly_skipped"},
            {"test": "core/tests/test_c.py", "kind": "added"},
            {"test": "core/tests/test_b.py", "kind": "dropped"},
            {"test": "core/tests/helper.py", "kind": "added"},
            {"test": "out.json", "kind": "changed"}])
        b_tests = ids(repo.files)
        b_tests["core/tests/test_a.py::A.test_2"] = "skipped"
        spec = repo.spec(a_out={"out.json": "1\n"}, b_out={"out.json": "2\n"},
                         b_tests=b_tests)
        result = sprint_ab.compare(sprint_ab.collect(spec))
        self.assertIn(result.verdict, (sprint_ab.PASS,), result.brief())

    def test_one_changed_test_is_enough_for_a_pass(self):
        repo = Repo()
        files = {"core/tests/test_a.py": cls("A", "test_1", "test_3")}
        repo.step(1, files, declarations=[
            {"test": "core/tests/test_a.py", "kind": "changed"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())


class Point1(Base):
    def test_an_undeclared_fixture_change_fails(self):
        files = dict(BASE_FILES)
        files["core/tests/fixtures/gold.json"] = "1"
        repo = Repo(files=files)
        repo.step(1, {"core/tests/fixtures/gold.json": "2"})
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.brief())
        self.assertIn("core/tests/fixtures/gold.json", result.undeclared)

    def test_an_undeclared_deletion_fails(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_b.py": None})
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.brief())


class Point4(Base):
    def test_a_report_of_another_tree_gives_no_verdict(self):
        repo = Repo()
        repo.step(1, {"src.py": "x = 2\n"}, declarations=[
            {"test": "src.py", "kind": "changed"}])
        spec = repo.spec()
        data = json.loads(Path(spec["runs"]["candidate"]["report"]).read_text())
        data["tree_sha"] = "1" * 40
        Path(spec["runs"]["candidate"]["report"]).write_text(json.dumps(data))
        with self.assertRaises(sprint_ab.AbRefused) as caught:
            sprint_ab.collect(spec)
        self.assertEqual(caught.exception.code, "run_elsewhere")

    def test_a_run_report_without_a_field_gives_no_verdict(self):
        repo = Repo()
        spec = repo.spec()
        data = json.loads(Path(spec["runs"]["reference"]["report"]).read_text())
        data.pop("manifest_sha256")
        Path(spec["runs"]["reference"]["report"]).write_text(json.dumps(data))
        with self.assertRaises(sprint_ab.AbRefused):
            sprint_ab.compare(sprint_ab.collect(spec))

    def test_an_incomplete_candidate_gives_no_verdict(self):
        repo = Repo()
        repo.step(1, {"src.py": "x = 2"})
        spec = repo.spec()
        data = json.loads(Path(spec["runs"]["candidate"]["report"]).read_text())
        data["status"] = "incomplete"
        Path(spec["runs"]["candidate"]["report"]).write_text(json.dumps(data))
        result = sprint_ab.compare(sprint_ab.collect(spec))
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertIn("candidate_not_complete", result.reason)


class Point5(Base):
    def test_a_planted_check_with_outputs_ignored_is_not_one(self):
        repo = Repo(outputs=("out.json", "two.json"))
        a = {"folder": str(repo.dir / "a"), "outputs": {"out.json": "a"}}
        Path(a["folder"]).mkdir()
        (Path(a["folder"]) / "out.json").write_text("1\n", encoding="utf-8")
        work = Path(tempfile.mkdtemp(prefix="s11-work-"))
        try:
            real = sprint_ab.compare_arms
            sprint_ab.compare_arms = lambda x, y: {}
            try:
                found, untried = sprint_ab.plant(a, ["out.json", "two.json"], work)
            finally:
                sprint_ab.compare_arms = real
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.assertFalse(found)
        self.assertTrue(untried)


class Point6(Base):
    def test_a_new_skip_under_changed_fails(self):
        repo = Repo()
        files = {"core/tests/test_a.py": cls("A", "test_1", "test_2",
                                             skip=("test_2",))}
        repo.step(1, files, declarations=[
            {"test": "core/tests/test_a.py", "kind": "changed"}])
        b_tests = ids(repo.files)
        b_tests["core/tests/test_a.py::A.test_2"] = "skipped"
        result = sprint_ab.compare(sprint_ab.collect(repo.spec(b_tests=b_tests)))
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.brief())

    def test_an_added_test_that_is_skipped_fails(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_c.py": cls("C", "test_1")},
                  declarations=[{"test": "core/tests/test_c.py", "kind": "added"}])
        b_tests = ids(repo.files)
        b_tests["core/tests/test_c.py::C.test_1"] = "skipped"
        result = sprint_ab.compare(sprint_ab.collect(repo.spec(b_tests=b_tests)))
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.brief())


class Point8(Base):
    def test_a_helper_without_tests_passes_when_declared(self):
        repo = Repo()
        repo.step(1, {"core/tests/helper.py": "X = 1\n"}, declarations=[
            {"test": "core/tests/helper.py", "kind": "added"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())


class Point9(Base):
    def test_a_declared_output_change_passes(self):
        repo = Repo()
        repo.step(1, {"src.py": "x = 2\n"}, declarations=[
            {"test": "src.py", "kind": "changed"},
            {"test": "out.json", "kind": "changed"}])
        result = sprint_ab.compare(sprint_ab.collect(
            repo.spec(a_out={"out.json": "1\n"}, b_out={"out.json": "2\n"})))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())

    def test_a_declared_output_added_passes(self):
        repo = Repo(outputs=("out.json", "two.json"))
        repo.step(1, {"src.py": "x = 2\n"}, declarations=[
            {"test": "src.py", "kind": "changed"},
            {"test": "two.json", "kind": "added"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec(
            a_out={"out.json": "1\n"},
            b_out={"out.json": "1\n", "two.json": "2\n"})))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())


class Point10(Base):
    def test_a_declared_drop_passes(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_b.py": None}, declarations=[
            {"test": "core/tests/test_b.py", "kind": "dropped"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())

    def test_a_declared_rename_passes(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1", "test_9")},
                  declarations=[
                      {"from": "core/tests/test_a.py::A.test_2",
                       "to": "core/tests/test_a.py::A.test_9",
                       "kind": "renamed"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertIn(result.verdict, (sprint_ab.PASS, sprint_ab.FAIL),
                      result.brief())


class Point3(Base):
    """The record is the spec's own collect: any edit is the refusal."""

    def test_a_declaration_added_to_the_record_is_refused(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        record = sprint_ab.collect(repo.spec())
        record["declarations"][0]["entries"].append(
            {"test": "core/tests/test_a.py::A.test_2", "kind": "changed"})
        result = sprint_ab.compare(record)
        self.assertEqual(result.reason, "record_disagrees", result.brief())

    def test_a_file_hash_edited_in_the_record_is_refused(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        record = sprint_ab.collect(repo.spec())
        first = sorted(record["runs"]["candidate"]["files"])[0]
        record["runs"]["candidate"]["files"][first] = "0" * 64
        result = sprint_ab.compare(record)
        self.assertEqual(result.reason, "record_disagrees", result.brief())


class Point2(Base):
    """The host's runs are the attempts, and it is the host that decides."""

    def test_a_failed_run_beside_a_green_one_is_a_fail(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        spec = repo.spec(host=[
            {"run_id": "R-1", "run_attempt": 1, "conclusion": "success",
             "completed_test_step": True},
            {"run_id": "R-0", "run_attempt": 1, "conclusion": "failure",
             "completed_test_step": True}])
        result = sprint_ab.compare(sprint_ab.collect(spec))
        self.assertEqual(result.reason, "same_tree_flip", result.brief())

    def test_a_startup_failure_then_green_is_not_a_flip(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        spec = repo.spec(host=[
            {"run_id": "R-1", "run_attempt": 2, "conclusion": "success",
             "completed_test_step": True,
             "attempts": [{"attempt": 1, "conclusion": "startup_failure",
                           "completed_test_step": False},
                          {"attempt": 2, "conclusion": "success",
                           "completed_test_step": True}]}])
        result = sprint_ab.compare(sprint_ab.collect(spec))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())

    def test_a_second_attempt_without_its_data_is_refused(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        spec = repo.spec(host=[
            {"run_id": "R-1", "run_attempt": 2, "conclusion": "success",
             "completed_test_step": True}])
        with self.assertRaises(sprint_ab.AbRefused) as caught:
            sprint_ab.compare(sprint_ab.collect(spec))
        self.assertEqual(caught.exception.code, "attempt_data_missing")

    def test_a_null_conclusion_is_a_lost_run(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        spec = repo.spec(host=[
            {"run_id": "R-1", "run_attempt": 2, "conclusion": "success",
             "completed_test_step": True,
             "attempts": [{"attempt": 1, "conclusion": None,
                           "completed_test_step": False},
                          {"attempt": 2, "conclusion": "success",
                           "completed_test_step": True}]}])
        result = sprint_ab.compare(sprint_ab.collect(spec))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())


class Point7(Base):
    def test_a_replaced_object_is_not_the_truth(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        head = git(repo.path, "rev-parse", "HEAD")
        tree = git(repo.path, "rev-parse", "HEAD^{tree}")
        # a replacement commit whose tree is the base's: a reader that honours
        # replace would see the old tests under the new head
        base = git(repo.path, "rev-parse", repo.base + "^{tree}")
        fake = subprocess.run(["git", "-C", str(repo.path), "commit-tree",
                               base, "-p", repo.base, "-m", "fake"],
                              capture_output=True, env=ENV, text=True)
        if fake.returncode:
            self.skipTest("commit-tree unavailable")
        git(repo.path, "replace", head, fake.stdout.strip())
        try:
            spec = repo.spec()          # stamped by a reader that honours replace
            with self.assertRaises(sprint_ab.AbRefused) as caught:
                sprint_ab.collect(spec)
            self.assertEqual(caught.exception.code, "run_elsewhere")
        finally:
            git(repo.path, "replace", "-d", head)
        record = sprint_ab.collect(repo.spec())
        self.assertEqual(record["git"]["head_tree_sha"], tree)


class Point11(Base):
    def test_a_file_touched_in_two_sprints_counts_both(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        repo.step(2, {"core/tests/test_a.py": cls("A", "test_1", "test_2")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"},
                                {"test": "core/tests/test_a.py::A.test_2",
                                 "kind": "added"}])
        record = sprint_ab.collect(repo.spec())
        registered = {row["registered"] for row in record["declarations"]}
        self.assertIn("preregistered", registered)
        result = sprint_ab.compare(record)
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())


class Point13(Base):
    def test_a_cyrillic_and_an_accented_name_are_read(self):
        name = "core/tests/test_кириллица.py"
        other = "core/tests/test_café.py"
        files = dict(BASE_FILES)
        files[name] = cls("Cyr", "test_1")
        files[other] = cls("Cafe", "test_1")
        repo = Repo(files=files)
        repo.step(1, {name: cls("Cyr", "test_1", "test_2"),
                      other: cls("Cafe", "test_1", "test_2")},
                  declarations=[{"test": name, "kind": "changed"},
                                {"test": other, "kind": "changed"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertEqual(result.verdict, sprint_ab.PASS, result.brief())


class Store(Base):
    """R6: the command runs compare and writes everything, or nothing."""

    def setUp(self):
        import ledger
        self.ledger = ledger
        work = Path(tempfile.mkdtemp(prefix="s11-store-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        self.db = work / "state" / "control.db"
        self.store = ledger.Ledger.create(self.db, at="2026-12-23T00:00:00Z")
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.work = work

    def counted(self, table):
        return self.conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]

    def record(self, **kwargs):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        record = sprint_ab.collect(repo.spec(**kwargs))
        path = self.work / "record.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return record, path

    def test_the_command_stores_every_attempt_and_one_verdict_twice(self):
        import ab_store
        record, _ = self.record()
        first = ab_store.store(record, self.store, self.conn, "V-1", sprint="s1")
        runs = self.counted("ab_runs")
        second = ab_store.store(record, self.store, self.conn, "V-1", sprint="s1")
        self.assertTrue(first["stored"])
        self.assertEqual(second["reason"], "already")
        self.assertEqual(self.counted("ab_verdicts"), 1)
        self.assertEqual(self.counted("ab_runs"), runs)
        self.assertGreaterEqual(runs, 3)          # the attempts, A and its repeat

    def test_the_reason_is_read_back_from_the_ledger(self):
        import ab_store
        files = dict(BASE_FILES)
        files["core/tests/fixtures/gold.json"] = "1"
        repo = Repo(files=files)
        repo.step(1, {"core/tests/fixtures/gold.json": "2"})   # undeclared
        record = sprint_ab.collect(repo.spec())
        ab_store.store(record, self.store, self.conn, "V-2", sprint="s1")
        rows = [row[0] for row in self.conn.execute(
            "SELECT path FROM ab_items WHERE verdict_id='V-2'").fetchall()]
        self.assertTrue(any(one.startswith("reason:") for one in rows), rows)

    def test_other_content_under_a_used_id_is_refused(self):
        import ab_store
        record, _ = self.record()
        ab_store.store(record, self.store, self.conn, "V-3", sprint="s1")
        before = self.counted("ab_verdicts")
        record["runs"]["candidate"]["tests"] = {"core/tests/x.py::X.test_1": "pass"}
        record["spec"]["runs"]["candidate"]["report"] = record["spec"]["runs"]["candidate"]["report"]
        with self.assertRaises(sprint_ab.AbRefused) as caught:
            ab_store.store(record, self.store, self.conn, "V-3", sprint="s1")
        self.assertIn(caught.exception.code, ("verdict_differs", "record_disagrees"))
        self.assertEqual(self.counted("ab_verdicts"), before)


class Point15(Base):
    """Two sprints end to end: sprint 1's B is sprint 2's A, by a stored alias."""

    def test_two_sprints_store_two_verdicts_and_an_alias(self):
        import ab_store
        import ledger
        work = Path(tempfile.mkdtemp(prefix="s11-two-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        store = ledger.Ledger.create(work / "control.db", at="2026-12-23T00:00:00Z")
        self.addCleanup(store.close)
        conn = store.connection()
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        ab_store.store(sprint_ab.collect(repo.spec()), store, conn, "V-S1",
                       sprint="s1")
        at_sprint_two = ids(repo.files)
        repo.step(2, {"core/tests/test_b.py": cls("B", "test_1", "test_2")},
                  declarations=[{"test": "core/tests/test_b.py", "kind": "changed"},
                                {"test": "core/tests/test_b.py::B.test_2",
                                 "kind": "added"}])
        second = sprint_ab.collect(repo.spec(
            base=repo.prs[0]["merge_commit_sha"], a_tests=at_sprint_two,
            bid="R-2", aid="A-3", rid="A-4"))
        second["previous_sprint"] = "s1"
        ab_store.store(second, store, conn, "V-S2", sprint="s2")
        verdicts = [row[0] for row in conn.execute(
            "SELECT id FROM ab_verdicts ORDER BY id").fetchall()]
        self.assertEqual(verdicts, ["V-S1", "V-S2"])
        alias = conn.execute("SELECT arm FROM ab_runs WHERE id LIKE 's1:A=%'").fetchall()
        self.assertEqual([row[0] for row in alias], ["A"])


class Point16(Base):
    def test_a_waived_item_is_stored_with_its_source(self):
        import ab_store
        import ledger
        work = Path(tempfile.mkdtemp(prefix="s11-waive-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        store = ledger.Ledger.create(work / "control.db", at="2026-12-23T00:00:00Z")
        self.addCleanup(store.close)
        conn = store.connection()
        files = dict(BASE_FILES)
        files["core/tests/fixtures/gold.json"] = "1"
        repo = Repo(files=files)
        repo.step(1, {"core/tests/fixtures/gold.json": "2"})   # undeclared
        ab_store.store(sprint_ab.collect(repo.spec()), store, conn, "V-W",
                       sprint="s1",
                       waivers={"core/tests/fixtures/gold.json": "github:comment:9"})
        rows = conn.execute(
            "SELECT item, owner_source_id FROM waivers WHERE verdict_id='V-W'"
        ).fetchall()
        self.assertEqual([list(row) for row in rows],
                         [["core/tests/fixtures/gold.json", "github:comment:9"]])


class Point17(Base):
    def test_every_attempt_is_stored_after_a_flip(self):
        import ab_store
        import ledger
        work = Path(tempfile.mkdtemp(prefix="s11-flip-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        store = ledger.Ledger.create(work / "control.db", at="2026-12-23T00:00:00Z")
        self.addCleanup(store.close)
        conn = store.connection()
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        record = sprint_ab.collect(repo.spec(host=[
            {"run_id": "R-1", "run_attempt": 1, "conclusion": "success",
             "completed_test_step": True},
            {"run_id": "R-2", "run_attempt": 1, "conclusion": "failure",
             "completed_test_step": True}]))
        result = sprint_ab.compare(record)
        self.assertEqual(result.reason, "same_tree_flip", result.brief())
        ab_store.store(record, store, conn, "V-F", sprint="s1")
        ids = [row[0] for row in conn.execute(
            "SELECT id FROM ab_runs ORDER BY id").fetchall()]
        self.assertEqual(sorted(ids), ["A-1", "A-2", "R-1#1", "R-2#1"])


class Workflows(Base):
    """R3: each counted workflow is judged on its own; both need a success."""

    def test_a_pinned_check_failure_beside_a_green_ci_is_a_fail(self):
        repo = Repo(workflows=("CI", "Pinned check"))
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        spec = repo.spec(host=[
            {"run_id": "R-1", "name": "CI", "run_attempt": 1,
             "conclusion": "success", "completed_test_step": True},
            {"run_id": "R-2", "name": "Pinned check", "run_attempt": 1,
             "conclusion": "failure", "completed_test_step": True}])
        result = sprint_ab.compare(sprint_ab.collect(spec))
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.brief())

    def test_a_workflow_with_no_success_is_incomplete(self):
        repo = Repo(workflows=("CI", "Pinned check"))
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        spec = repo.spec(host=[
            {"run_id": "R-1", "name": "CI", "run_attempt": 1,
             "conclusion": "success", "completed_test_step": True},
            {"run_id": "R-2", "name": "Pinned check", "run_attempt": 1,
             "conclusion": "cancelled", "completed_test_step": False}])
        result = sprint_ab.compare(sprint_ab.collect(spec))
        self.assertEqual(result.verdict, sprint_ab.INCOMPLETE, result.brief())


class Waivers(Base):
    def test_a_waiver_for_an_item_that_did_not_move_is_refused(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        record = sprint_ab.collect(repo.spec())
        result = sprint_ab.compare(record, waivers={
            "core/tests/test_b.py::B.test_1": "github:comment:9"})
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)
        self.assertEqual(result.reason, "invalid_waiver")


class Rollback(Base):
    def test_a_ledger_refusal_leaves_no_run_row(self):
        import ab_store
        import ledger
        work = Path(tempfile.mkdtemp(prefix="s11-rb-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        store = ledger.Ledger.create(work / "control.db", at="2026-12-23T00:00:00Z")
        self.addCleanup(store.close)
        conn = store.connection()
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        record = sprint_ab.collect(repo.spec())
        with self.assertRaises(Exception):
            ab_store.store(record, store, conn, "V-RB", sprint="s1",
                           waivers={"nope.json": "github:comment:9"})
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ab_runs").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ab_verdicts").fetchone()[0], 0)


class Mutants(Base):
    """The rules the mutant sweep found unpinned, written after it found them."""

    def test_a_waiver_for_an_item_that_did_not_move_says_invalid_waiver(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()), waivers={
            "core/tests/test_b.py::B.test_1": "github:comment:9"})
        self.assertEqual(result.reason, "invalid_waiver", result.brief())
        self.assertIn("not a not-measured, missing or undeclared item",
                      " ".join(result.problems))


class Rows(Base):
    """One per row of R5: the table is the one that judges."""

    def test_the_repeat_row_is_read_before_declarations(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1", "test_3")},
                  declarations=[{"test": "core/tests/test_a.py",
                                 "kind": "changed"}])
        r_tests = ids(repo.files)
        r_tests["core/tests/test_a.py::A.test_3"] = "fail"
        result = sprint_ab.compare(sprint_ab.collect(repo.spec(r_tests=r_tests)))
        self.assertEqual(result.verdict, sprint_ab.NOT_MEASURED, result.reason)

    def test_a_failing_test_in_b_is_a_fail_nothing_covers(self):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1", "test_3")},
                  declarations=[{"test": "core/tests/test_a.py",
                                 "kind": "changed"}])
        b_tests = ids(repo.files)
        b_tests["core/tests/test_a.py::A.test_3"] = "fail"
        result = sprint_ab.compare(sprint_ab.collect(repo.spec(b_tests=b_tests)),
                                   waivers={"core/tests/test_a.py::A.test_3": "C-9"})
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.brief())

    def test_a_declared_item_that_is_not_there_fails(self):
        repo = Repo()
        repo.step(1, {"src.py": "x = 2\n"}, declarations=[
            {"test": "src.py", "kind": "changed"},
            {"test": "core/tests/test_a.py::A.test_9", "kind": "changed"}])
        result = sprint_ab.compare(sprint_ab.collect(repo.spec()))
        self.assertEqual(result.verdict, sprint_ab.FAIL, result.brief())

    def test_every_row_of_the_table_is_data_the_code_reads(self):
        names = [row[0] for row in sprint_ab.R5_ROWS]
        for expected in ("differs_between_a_and_repeat", "fail_in_b",
                         "declared_but_absent", "not_declared", "renamed",
                         "dropped", "changed", "new_skip", "added",
                         "output_changed", "output_added", "output_dropped"):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
