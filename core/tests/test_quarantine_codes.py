"""S3-O31: one node per refusal code in `core/quarantine.py` and
`core/serial_run.py` — each raises EXACTLY its own code on the shipped path.

`docs/controls/pending.json` named, for these codes, only the nearest node (one
that raises a neighbouring code); a red checker was green without a proof. These
nodes replace those rows. Each was seen red with its own raise cut.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QUARANTINE = ROOT / "core" / "quarantine.py"
SERIAL = ROOT / "core" / "serial_run.py"
sys.path.insert(0, str(ROOT / "core"))

import quarantine  # noqa: E402
import serial_run  # noqa: E402


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, timeout=300)


def complete_entry(test="tests/test_one.py", commit="a" * 40):
    """A serial entry that is complete: the loader refuses a partial one first."""
    return {"test": test, "ticket": "PROJ-1", "commit": commit,
            "logs": ["a" * 64, "b" * 64], "reason": "load-sensitive"}


def env_without_alone():
    return {key: value for key, value in os.environ.items()
            if key != quarantine.ALONE_ENV}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codes-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@e"]):
            git(args, self.repo)
        (self.repo / "serial.json").write_text("[]", encoding="utf-8")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_one.py").write_text(
            "def test_one():\n    assert True\n", encoding="utf-8")
        git(["add", "-A"], self.repo)
        git(["commit", "-qm", "one"], self.repo)
        self.head = git(["rev-parse", "HEAD"], self.repo).stdout.strip()

    def code_of(self, call):
        with self.assertRaises((quarantine.QuarantineRefused,
                                serial_run.Refused)) as caught:
            call()
        return caught.exception.code

    def quarantine_cli(self, history, *extra, repo=None):
        path = self.tmp / "history.json"
        path.write_text(json.dumps(history), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(QUARANTINE), "--history", str(path),
             "--serial", str((repo or self.repo) / "serial.json"),
             "--root", str(repo or self.repo), *extra],
            capture_output=True, text=True, timeout=300, env=env_without_alone())


class QuarantineCodes(Base):
    def test_document_shape(self):
        self.assertEqual(self.code_of(
            lambda: quarantine.evaluate({"tests": ["not an object"]})),
            "document_shape")

    def test_duplicate_test_rows(self):
        row = {"test": "t", "red": {"run_id": "r", "sha": "a", "tree": "t1",
                                    "outcome": "failed"},
               "green": {"run_id": "g", "sha": "b", "tree": "t1",
                         "outcome": "passed"}}
        self.assertEqual(self.code_of(
            lambda: quarantine.evaluate({"tests": [row, dict(row)]})),
            "duplicate_test_rows")

    def test_history_empty(self):
        self.assertEqual(self.code_of(
            lambda: quarantine.evaluate({"tests": []})), "history_empty")

    def test_run_outcome_unknown(self):
        row = {"test": "t", "red": {"run_id": "r", "sha": "a", "tree": "t1",
                                    "outcome": "weird"},
               "green": {"run_id": "g", "sha": "b", "tree": "t1",
                         "outcome": "passed"}}
        self.assertEqual(self.code_of(
            lambda: quarantine.evaluate({"tests": [row]})),
            "run_outcome_unknown")

    def test_serial_entry_duplicate(self):
        entry = complete_entry()
        path = self.tmp / "serial-list.json"
        path.write_text(json.dumps([entry, dict(entry)]), encoding="utf-8")
        self.assertEqual(self.code_of(lambda: quarantine.load_serial(str(path))),
                         "serial_entry_duplicate")

    def test_serial_list_unreadable(self):
        self.assertEqual(self.code_of(
            lambda: quarantine.load_serial(str(self.tmp / "absent.json"))),
            "serial_list_unreadable")

    def test_serial_run_other_head(self):
        record = self.tmp / "record.json"
        record.write_text(json.dumps({
            "schema": quarantine.ALONE_SCHEMA,
            "repo": {"head": "a" * 40}, "list": {"sha256": "0" * 64},
            "runs": {}}), encoding="utf-8")
        self.assertEqual(self.code_of(lambda: quarantine.load_alone(
            str(record), repo=self.repo, head="b" * 40)),
            "serial_run_other_head")

    def test_serial_run_other_list(self):
        record = self.tmp / "record.json"
        record.write_text(json.dumps({
            "schema": quarantine.ALONE_SCHEMA,
            "repo": {"head": "a" * 40}, "list": {"sha256": "0" * 64},
            "runs": {}}), encoding="utf-8")
        self.assertEqual(self.code_of(lambda: quarantine.load_alone(
            str(record), repo=self.repo, list_path=str(self.repo / "serial.json"))),
            "serial_run_other_list")

    def test_serial_run_tracked(self):
        inside = self.repo / "record.json"
        inside.write_text("{}", encoding="utf-8")
        self.assertEqual(self.code_of(lambda: quarantine.load_alone(
            str(inside), repo=self.repo)), "serial_run_tracked")

    def test_serial_run_undecided(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        record = self.tmp / "record.json"
        record.write_text("{}", encoding="utf-8")
        self.assertEqual(self.code_of(lambda: quarantine.load_alone(
            str(record), repo=plain)), "serial_run_undecided")

    def test_serial_run_unreadable(self):
        record = self.tmp / "record.json"
        record.write_text("not json", encoding="utf-8")
        self.assertEqual(self.code_of(
            lambda: quarantine.load_alone(str(record), repo=self.repo)),
            "serial_run_unreadable")

    def test_serial_run_unbound(self):
        # the CLI: a record named, a root with no HEAD, no --head
        fresh = self.tmp / "fresh"
        fresh.mkdir()
        git(["init", "-q"], fresh)
        (fresh / "serial.json").write_text("[]", encoding="utf-8")
        record = self.tmp / "record.json"
        record.write_text(json.dumps({"schema": quarantine.ALONE_SCHEMA,
                                      "repo": {"head": ""}, "list": {"sha256": ""},
                                      "runs": {}}), encoding="utf-8")
        done = self.quarantine_cli({"tests": []}, "--alone", str(record),
                                   repo=fresh)
        self.assertEqual(json.loads(done.stdout)["code"], "serial_run_unbound")


class SerialRunCodes(Base):
    def test_serial_archive_failed(self):
        target = self.tmp / "not-a-dir"
        target.write_text("x", encoding="utf-8")
        self.assertEqual(self.code_of(
            lambda: serial_run._extract(self.repo, self.head, target)),
            "serial_archive_failed")

    def test_serial_command_invalid(self):
        self.assertEqual(self.code_of(lambda: serial_run._command("not json")),
                         "serial_command_invalid")

    def test_serial_command_failed(self):
        with self.assertRaises(serial_run.Refused) as caught:
            serial_run._run_one(self.repo, {"test": "t", "commit": self.head},
                                json.dumps([str(self.tmp / "absent-program")]), 60)
        self.assertEqual(caught.exception.code, "serial_command_failed")

    def test_serial_commit_missing(self):
        self.assertEqual(self.code_of(
            lambda: serial_run._run_one(self.repo,
                                        {"test": "t", "commit": "d" * 40},
                                        json.dumps([sys.executable, "-c", "pass"]),
                                        60)),
            "serial_commit_missing")

    def test_serial_entry_not_under_head(self):
        other = self.tmp / "other"
        other.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@e"]):
            git(args, other)
        (other / "x.txt").write_text("x", encoding="utf-8")
        git(["add", "-A"], other)
        git(["commit", "-qm", "side"], other)
        side = git(["rev-parse", "HEAD"], other).stdout.strip()
        git(["fetch", "-q", str(other), "HEAD"], self.repo)
        (self.repo / "serial.json").write_text(json.dumps([
            complete_entry(test="tests/test_one.py", commit=side)]),
            encoding="utf-8")
        self.assertEqual(self.code_of(lambda: serial_run.run(
            self.repo, self.repo / "serial.json",
            command=json.dumps([sys.executable, "{test}"]))),
            "serial_entry_not_under_head")

    def test_serial_record_unwritable(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("x", encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(SERIAL), "--repo", str(self.repo),
             "--list", "serial.json", "--out", str(blocker / "record.json")],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(json.loads(done.stdout)["code"],
                         "serial_record_unwritable")

    def test_serial_repo_unreadable(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(self.code_of(
            lambda: serial_run._head(plain)), "serial_repo_unreadable")

    def test_serial_run_timeout(self):
        self.assertEqual(self.code_of(lambda: serial_run._run_one(
            self.repo, {"test": "t", "commit": self.head},
            json.dumps([sys.executable, "-c", "import time; time.sleep(10)"]), 1)),
            "serial_run_timeout")


if __name__ == "__main__":
    unittest.main()
