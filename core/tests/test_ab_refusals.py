#!/usr/bin/env python3
"""One test per refusal code the A/B tool can raise, each with its smallest input.

Three tables, one per module, and one `subTest` per code. A case asserts the exact
code, so a refactor that turns one refusal into another is visible here and in the
row of `docs/controls/pending.json` that names this class.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))
sys.path.insert(0, str(_HERE))

import ab_git  # noqa: E402
import ab_store  # noqa: E402
import sprint_ab as ab  # noqa: E402
from test_sprint_ab import Repo, cls, git  # noqa: E402


def code_of(call):
    """The `AbRefused` code of a call; a call that does not refuse is a failure."""
    try:
        call()
    except ab.AbRefused as exc:
        return exc.code
    return None


class StoreRefusals(unittest.TestCase):
    """core/ab_store.py: four codes."""

    def setUp(self):
        import ledger
        work = Path(tempfile.mkdtemp(prefix="s11-rc-store-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        self.store = ledger.Ledger.create(work / "control.db",
                                          at="2026-12-23T00:00:00Z")
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()

    def record(self, declarations=None):
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=declarations or [{"test": "core/tests/test_a.py",
                                                 "kind": "changed"}])
        return ab.collect(repo.spec())

    def test_every_code_of_the_store(self):
        cases = [
            ("sprint_missing", lambda: ab_store.store(
                {**self.record(), "sprint": ""}, self.store, self.conn, "V-1")),
            ("alias_run_missing", lambda: ab_store.store(
                {**self.record(), "previous_sprint": "s1",
                 "runs": {**self.record()["runs"],
                          "candidate": {**self.record()["runs"]["candidate"],
                                        "run_id": ""}}},
                self.store, self.conn, "V-2")),
        ]
        for expected, call in cases:
            with self.subTest(code=expected):
                self.assertEqual(code_of(call), expected)

    def test_a_reused_run_id_with_other_content(self):
        record = self.record()
        ab_store.store(record, self.store, self.conn, "V-3", sprint="s1")
        other = self.record()
        other["runs"]["reference"]["tree_sha"] = "1" * 40
        self.assertEqual(code_of(lambda: ab_store.store(
            other, self.store, self.conn, "V-4", sprint="s1")), "run_differs")

    def test_other_content_under_a_used_verdict_id(self):
        record = self.record()
        ab_store.store(record, self.store, self.conn, "V-5", sprint="s1")
        other = self.record()
        second = self.conn.execute(
            "SELECT a_tree_sha FROM ab_verdicts WHERE id='V-5'").fetchone()[0]
        other["runs"]["reference"]["tree_sha"] = second       # same trees…
        other["declarations"] = []                            # …another verdict
        self.assertIn(code_of(lambda: ab_store.store(
            other, self.store, self.conn, "V-5", sprint="s2")),
            ("verdict_differs", "record_disagrees"))


class GitRefusals(unittest.TestCase):
    """core/ab_git.py: ten codes, each from a repository that is wrong in one way."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-rc-git-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def pair(self, files):
        path = self.repo_with(files)
        return str(path), self.first(path)

    def write(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def load(self, name, data):
        return self.write(name, json.dumps(data))

    def test_every_code_of_the_git_half(self):
        repo = Repo()
        repo.step(1, {"src.py": "x = 2"})
        base = repo.base
        head = git(repo.path, "rev-parse", "HEAD")
        cases = []
        cases.append(("empty_range", lambda: ab_git.git_facts(
            str(repo.path), head, head, [])))
        cases.append(("git_failed", lambda: ab_git.git_facts(
            str(repo.path), "nope", head, [])))
        cases.append(("manifest_missing", lambda: ab_git.manifest_of(
            self.pair({})[0], self.pair({})[1], self.pair({})[1])))
        cases.append(("manifest_invalid", lambda: ab_git.manifest_of(
            *self.pair({"docs/ab/manifest.json": "{}"}),
            self.pair({"docs/ab/manifest.json": "{}"})[1])))
        broken = self.repo_with({"docs/ab/derived.json": "not json"})
        cases.append(("json_invalid", lambda: ab_git._json_at(
            str(broken), self.first(broken), "docs/ab/derived.json")))
        cases.append(("baseline_missing", lambda: ab_git.baseline_counts(
            *self.pair({}))))
        cases.append(("baseline_invalid", lambda: ab_git.baseline_counts(
            str(self.repo_with({"docs/baseline/baseline.json": "[]"})),
            self.first(self.repo_with({"docs/baseline/baseline.json": "[]"})))))
        cases.append(("declaration_invalid", lambda: ab_git.declarations_of(
            str(self.repo_with({"docs/ab/declarations/1.json": "[1]",
                                "docs/ab/manifest.json": '{"suites":["s"]}'})),
            self.first(self.repo_with({"docs/ab/declarations/1.json": "[1]",
                                       "docs/ab/manifest.json": '{"suites":["s"]}'})),
            [{"number": 1}],
            {"docs/ab/declarations/1.json": "x"})))
        cases.append(("test_file_missing", lambda: ab_git.test_ids(
            *self.pair({}), "core/tests/nope.py")))
        for expected, call in cases:
            with self.subTest(code=expected):
                self.assertEqual(code_of(call), expected)

    def empty_repo(self):
        path = self.tmp / "empty"
        if not (path / ".git").is_dir():
            path.mkdir(parents=True, exist_ok=True)
            git(path, "init", "-q", "-b", "main", ".")
            git(path, "config", "core.autocrlf", "false")
            (path / "keep.txt").write_text("x", encoding="utf-8")
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", "one")
        return path

    def repo_with(self, files):
        name = "with-%d" % abs(hash(tuple(sorted(files))))
        path = self.tmp / name
        if not (path / ".git").is_dir():
            path.mkdir(parents=True, exist_ok=True)
            git(path, "init", "-q", "-b", "main", ".")
            git(path, "config", "core.autocrlf", "false")
            (path / "keep.txt").write_text("x", encoding="utf-8")
            for rel, text in files.items():
                target = path / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", "one")
        return path

    def first(self, path=None):
        return git(path or self.empty_repo(), "rev-parse", "HEAD")

    def second(self, path=None):
        path = path or self.empty_repo()
        target = path / "second.txt"
        if not target.exists():
            target.write_text("y", encoding="utf-8")
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", "two")
        return git(path, "rev-parse", "HEAD")


class ToolRefusals(unittest.TestCase):
    """core/sprint_ab.py: ten codes, each from one wrong input."""

    def fresh(self):
        """A repository with one step PR, and its spec: each case gets its own."""
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py",
                                 "kind": "changed"}])
        return repo, repo.spec()

    def test_every_code_of_the_tool(self):
        cases = [
            ("spec_invalid", lambda: ab.collect({"repo": {}})),
            ("run_incomplete", lambda: self.bad_report("reference",
                                                       drop="run_id")),
            ("run_invalid", lambda: self.bad_report("reference",
                                                    status="nonsense")),
            ("run_elsewhere", lambda: self.bad_report("candidate",
                                                      tree="1" * 40)),
            ("run_manifest_differs", lambda: self.bad_report("candidate",
                                                             manifest="1" * 64)),
            ("host_invalid", lambda: self.host_case([{"run_id": "R-1"}])),
            ("attempt_data_missing", lambda: self.attempt_case()),
        ]
        for expected, call in cases:
            with self.subTest(code=expected):
                self.assertEqual(code_of(call), expected)

    def host_case(self, runs):
        _, spec = self.fresh()
        return ab.collect({**spec, "host": {**spec["host"],
                                            "runs": self.host(runs)}})

    def attempt_case(self):
        repo, spec = self.fresh()
        head = git(repo.path, "rev-parse", "HEAD")
        return ab.compare(ab.collect({**spec, "host": {**spec["host"], "runs": self.host(
            [{"run_id": "R-1", "head_sha": head, "run_attempt": 2,
              "conclusion": "success", "completed_test_step": True}])}}))

    def test_the_command_answers_waiver_invalid_with_exit_two(self):
        import contextlib
        import io
        _, spec = self.fresh()
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            status = ab.main(["compare", spec["runs"]["candidate"]["report"],
                              "--waiver", "no-equals"])
        self.assertEqual(status, 2)
        self.assertIn("waiver_invalid", out.getvalue())

    def bad_report(self, arm, drop=None, tree=None, manifest=None, status=None):
        _, spec = self.fresh()
        path = Path(spec["runs"][arm]["report"])
        data = json.loads(path.read_text(encoding="utf-8"))
        if drop:
            data.pop(drop)
        if tree:
            data["tree_sha"] = tree
        if manifest:
            data["manifest_sha256"] = manifest
        if status:
            data["status"] = status
        path.write_text(json.dumps(data), encoding="utf-8")
        return ab.collect(spec)

    def host(self, runs):
        path = Path(tempfile.mkdtemp(prefix="s11-rc-host-")) / "host.json"
        path.write_text(json.dumps({"workflow_runs": runs}), encoding="utf-8")
        return str(path)

if __name__ == "__main__":
    unittest.main()


class CommandLine(unittest.TestCase):
    """Point 14: the store command in a real subprocess, twice, then other content."""

    def setUp(self):
        import ledger
        work = Path(tempfile.mkdtemp(prefix="s11-cli-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        self.work = work
        self.db = work / "state" / "control.db"
        store = ledger.Ledger.create(self.db, at="2026-12-23T00:00:00Z")
        store.close()
        repo = Repo()
        repo.step(1, {"core/tests/test_a.py": cls("A", "test_1")},
                  declarations=[{"test": "core/tests/test_a.py", "kind": "changed"}])
        self.record = work / "record.json"
        self.record.write_text(json.dumps(ab.collect(repo.spec())), encoding="utf-8")

    def run_store(self, verdict_id):
        return subprocess.run(
            [sys.executable, str(_ROOT / "core" / "sprint_ab.py"), "store",
             str(self.record), "--state", str(self.db),
             "--verdict-id", verdict_id, "--sprint", "s1"],
            capture_output=True, text=True)

    def rows(self, table):
        import sqlite3
        conn = sqlite3.connect(str(self.db))
        try:
            return conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        finally:
            conn.close()

    def test_twice_writes_once_and_other_content_is_refused(self):
        first = self.run_store("V-CLI")
        self.assertEqual(first.returncode, 0, first.stderr[-400:])
        runs, verdicts = self.rows("ab_runs"), self.rows("ab_verdicts")
        second = self.run_store("V-CLI")
        self.assertEqual(second.returncode, 0, second.stderr[-400:])
        self.assertEqual((self.rows("ab_runs"), self.rows("ab_verdicts")),
                         (runs, verdicts))
        data = json.loads(self.record.read_text(encoding="utf-8"))
        data["sprint"] = "s2"                       # another content, same id
        data["declarations"] = []
        self.record.write_text(json.dumps(data), encoding="utf-8")
        third = self.run_store("V-CLI")
        self.assertNotEqual(third.returncode, 0)
        self.assertIn("verdict_differs", third.stderr + third.stdout)
