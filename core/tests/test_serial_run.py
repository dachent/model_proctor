#!/usr/bin/env python3
"""CTL-5#2 (plan R24): the serial list's own run is produced and read.

The rule: a test that fails under load and passes alone is not retried into a
pass -- the lane puts it on the `serial` list, and CI runs that list **alone, on
the commit that carries the entry, after the other tests**. Green alone decides
it; red alone is a failure; no run at all leaves it undecided, and the red run
stays red. Until now nobody produced that run, so every serial entry stayed
`serial_run_alone` for ever.

Two halves, both through shipped code:
  * `core/serial_run.py` is the CI leg: it takes each entry's own commit out of
    git, runs that one test there and writes the record the gate reads;
  * `core/quarantine.py` and `core/sprint_ab.py` read the record (the A/B gate's
    own path is `_same_tree_flips`, which calls the same `decide`).

A temporary repository is built under the system temp folder; nothing here
touches the harness repository or the network.

Run: python -m unittest discover -s core/tests -p "test_serial_run.py" -v
"""
import json
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import quarantine  # noqa: E402
import serial_run  # noqa: E402
import sprint_ab  # noqa: E402

DIGEST_ONE = "1" * 64
DIGEST_TWO = "2" * 64
ENTRY_COMMIT = "c" * 40


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, timeout=120)


def a_repository(root):
    """A target with two tests: one quiet, one that fails; and a serial list.

    The list's entries name the **first** commit -- the one that added them --
    so the leg has to run them there, not at the head that adds the list.
    """
    repo = Path(root) / "target"
    repo.mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_quiet.py").write_text(
        "import sys\nsys.exit(0)\n", encoding="utf-8")
    (repo / "tests" / "test_loud.py").write_text(
        "import sys\nsys.exit(1)\n", encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "config", "user.name", "fixture")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the two tests")
    added = git(repo, "rev-parse", "HEAD").stdout.strip()
    entries = [{"test": "tests/test_quiet.py", "ticket": "PROJ-1",
                "commit": added, "logs": [DIGEST_ONE, DIGEST_TWO],
                "reason": "fails only beside the slow suite"},
               {"test": "tests/test_loud.py", "ticket": "PROJ-2",
                "commit": added, "logs": [DIGEST_TWO, DIGEST_ONE],
                "reason": "fails under load"}]
    (repo / "serial.json").write_text(json.dumps(entries), encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the serial list")
    return repo, added


class Produce(unittest.TestCase):
    """The CI leg: each listed test, alone, on the commit that carries it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="serial-run-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.added = a_repository(self.tmp)

    def run_leg(self, *extra):
        return subprocess.run(
            [sys.executable, str(ROOT / "core" / "serial_run.py"),
             "--repo", str(self.repo), "--list", "serial.json",
             "--out", str(self.tmp / "serial-run.json"),
             "--command", json.dumps([sys.executable, "{test}"]), *extra],
            capture_output=True, text=True, timeout=600,
            env=dict(os.environ, PYTHONIOENCODING="utf-8"))

    def test_the_record_states_each_test_s_own_run_on_its_own_commit(self):
        done = self.run_leg()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        record = json.loads((self.tmp / "serial-run.json").read_text(
            encoding="utf-8"))
        self.assertEqual(record["schema"], serial_run.SCHEMA)
        runs = record["runs"]
        self.assertEqual(sorted(runs), ["tests/test_loud.py",
                                        "tests/test_quiet.py"])
        quiet, loud = runs["tests/test_quiet.py"], runs["tests/test_loud.py"]
        for row in (quiet, loud):
            self.assertEqual(row["sha"], self.added)
            self.assertIs(row["run_alone"], True)
            self.assertTrue(row["tree"])
            self.assertTrue(row["run_id"])
        self.assertEqual(quiet["outcome"], "passed")
        self.assertEqual(loud["outcome"], "failed")
        self.assertNotEqual(quiet["run_id"], loud["run_id"])

    def test_the_head_the_job_names_is_the_one_recorded(self):
        """60: a PR checkout is a merge commit; the job names the judged head."""
        merge = git(self.repo, "rev-parse", "HEAD~1").stdout.strip()
        done = self.run_leg("--head", merge)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        record = json.loads((self.tmp / "serial-run.json").read_text(
            encoding="utf-8"))
        self.assertEqual(record["repo"]["head"], merge)

    def test_an_entry_not_under_the_judged_head_is_refused_by_name(self):
        """60: the entry's own commit must be reachable from the judged head."""
        other = self.tmp / "other"
        other.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@e"]):
            subprocess.run(["git", "-C", str(other), *args], check=True,
                           capture_output=True)
        (other / "side.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(other), "add", "-A"], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(other), "commit", "-qm", "side"],
                       check=True, capture_output=True)
        side = subprocess.run(["git", "-C", str(other), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(self.repo), "fetch", "-q", str(other),
                        "HEAD"], check=True, capture_output=True)
        (self.repo / "serial.json").write_text(json.dumps([
            {"test": "tests/test_quiet.py", "ticket": "PROJ-1",
             "commit": side, "logs": [DIGEST_ONE, DIGEST_TWO],
             "reason": "not under the head"}]), encoding="utf-8")
        done = self.run_leg()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"],
                         "serial_entry_not_under_head")

    def test_a_leg_where_everything_passes_exits_zero(self):
        (self.repo / "serial.json").write_text(json.dumps([
            {"test": "tests/test_quiet.py", "ticket": "PROJ-1",
             "commit": self.added, "logs": [DIGEST_ONE, DIGEST_TWO],
             "reason": "fails only beside the slow suite"}]), encoding="utf-8")
        done = self.run_leg()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        record = json.loads((self.tmp / "serial-run.json").read_text(
            encoding="utf-8"))
        self.assertEqual(record["runs"]["tests/test_quiet.py"]["outcome"],
                         "passed")

    def test_an_empty_list_is_a_green_no_op(self):
        (self.repo / "serial.json").write_text("[]", encoding="utf-8")
        done = self.run_leg()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        record = json.loads((self.tmp / "serial-run.json").read_text(
            encoding="utf-8"))
        self.assertEqual(record["runs"], {})

    def test_a_commit_the_repository_does_not_hold_is_refused(self):
        (self.repo / "serial.json").write_text(json.dumps([
            {"test": "tests/test_quiet.py", "ticket": "PROJ-1",
             "commit": "d" * 40, "logs": [DIGEST_ONE, DIGEST_TWO],
             "reason": "gone"}]), encoding="utf-8")
        done = self.run_leg()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("serial_commit_missing", done.stdout + done.stderr)

    def test_an_unusable_list_is_refused_not_read_as_empty(self):
        (self.repo / "serial.json").write_text("{not a list", encoding="utf-8")
        done = self.run_leg()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(done.returncode, 2)


def history():
    return {"tests": [{
        "test": "tests/test_quiet.py",
        "red": {"run_id": "run-red", "sha": "a" * 40, "tree": "t1",
                "outcome": "failed"},
        "green": {"run_id": "run-green", "sha": "b" * 40, "tree": "t1",
                  "outcome": "passed"}}]}


def entry():
    return {"test": "tests/test_quiet.py", "ticket": "PROJ-1",
            "commit": ENTRY_COMMIT, "logs": [DIGEST_ONE, DIGEST_TWO],
            "reason": "fails only beside the slow suite"}


def alone(outcome="passed", sha=ENTRY_COMMIT):
    return {"run_id": "serial-run-1", "sha": sha, "tree": "t2",
            "outcome": outcome, "run_alone": True}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


JUDGED = "e" * 40


def record(runs, head=JUDGED, list_sha=None):
    """A record as the CI leg writes it: bound to a head and to the list."""
    return {"schema": serial_run.SCHEMA, "generated_at": "2026-12-28T00:00:00Z",
            "repo": {"head": head},
            "list": {"path": "docs/controls/serial.json",
                     "sha256": list_sha or DIGEST_ONE},
            "runs": runs}


class Read(unittest.TestCase):
    """The gate: the record decides, and nothing else does."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="serial-gate-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def gate(self, runs=None, broken=False, extra=(), head=JUDGED, root=None,
             list_sha=None):
        history_path = self.tmp / "history.json"
        history_path.write_text(json.dumps(history()), encoding="utf-8")
        serial_path = self.tmp / "serial.json"
        serial_path.write_text(json.dumps([entry()]), encoding="utf-8")
        record_path = self.tmp / "serial-run.json"
        argv = ["--history", str(history_path), "--serial", str(serial_path),
                "--head", head]
        if root is not None:
            argv += ["--root", str(root)]
        if broken:
            record_path.write_text("{not json", encoding="utf-8")
            argv += ["--alone", str(record_path)]
        elif runs is not None:
            record_path.write_text(json.dumps(record(
                runs, head=head,
                list_sha=list_sha or digest(serial_path))), encoding="utf-8")
            argv += ["--alone", str(record_path)]
        return subprocess.run(
            [sys.executable, str(ROOT / "core" / "quarantine.py"), *argv],
            capture_output=True, text=True, timeout=300,
            env={key: value for key, value in os.environ.items()
                 if key != getattr(quarantine, "ALONE_ENV", "BVH_SERIAL_RUN")})

    def answer(self, done):
        return json.loads((done.stdout or "").strip())

    def test_green_alone_decides_the_flip_and_the_red_run_stays_red(self):
        done = self.gate({"tests/test_quiet.py": alone("passed")})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = self.answer(done)
        self.assertTrue(report["ok"])
        verdict = report["verdicts"][0]
        self.assertEqual((verdict["action"], verdict["code"]),
                         ("allow", "serial_passed"))
        self.assertIn("the red run stays red", verdict["detail"])

    def test_red_alone_is_a_failure(self):
        done = self.gate({"tests/test_quiet.py": alone("failed")})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = self.answer(done)
        self.assertEqual(report["code"], "failed")
        verdict = report["verdicts"][0]
        self.assertEqual((verdict["action"], verdict["code"]),
                         ("failed", "fails_alone"))

    def test_no_run_at_all_stays_undecided(self):
        done = self.gate(None)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        verdict = self.answer(done)["verdicts"][0]
        self.assertEqual((verdict["action"], verdict["code"]),
                         ("undecided", "serial_run_alone"))

    def test_a_run_on_another_commit_does_not_decide(self):
        done = self.gate({"tests/test_quiet.py": alone("passed", sha="d" * 40)})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        verdict = self.answer(done)["verdicts"][0]
        self.assertEqual((verdict["action"], verdict["code"]),
                         ("quarantine", "alone_run_other_commit"))

    def test_a_broken_record_is_refused_by_name(self):
        done = self.gate(broken=True)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.answer(done)["code"], "serial_run_unreadable")

    def test_a_record_of_another_head_is_refused_by_name(self):
        serial = self.tmp / "serial.json"
        serial.write_text(json.dumps([entry()]), encoding="utf-8")
        history_path = self.tmp / "history.json"
        history_path.write_text(json.dumps(history()), encoding="utf-8")
        path = self.tmp / "elsewhere.json"
        path.write_text(json.dumps(record(
            {"tests/test_quiet.py": alone("passed")}, head="f" * 40,
            list_sha=digest(serial))), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(ROOT / "core" / "quarantine.py"),
             "--history", str(history_path), "--serial", str(serial),
             "--head", JUDGED, "--alone", str(path)],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.answer(done)["code"], "serial_run_other_head")

    def test_a_record_of_another_list_is_refused_by_name(self):
        done = self.gate({"tests/test_quiet.py": alone("passed")},
                         list_sha="9" * 64)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.answer(done)["code"], "serial_run_other_list")


class Tracked(unittest.TestCase):
    """The record is a run's artifact, never a file the branch can commit."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="serial-tracked-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "target"
        (self.repo / "docs" / "controls").mkdir(parents=True)
        (self.repo / "serial.json").write_text(json.dumps([entry()]),
                                               encoding="utf-8")
        # the forged record: a green alone run, committed with the branch
        self.forged = self.repo / "docs" / "controls" / "serial-run.json"
        self.forged.write_text(json.dumps(record(
            {"tests/test_quiet.py": alone("passed")})), encoding="utf-8")
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "fixture@example.invalid")
        git(self.repo, "config", "user.name", "fixture")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the forged record")
        self.head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.history = self.tmp / "history.json"
        self.history.write_text(json.dumps(history()), encoding="utf-8")

    def gate(self, *extra):
        return subprocess.run(
            [sys.executable, str(ROOT / "core" / "quarantine.py"),
             "--history", str(self.history), "--serial", str(self.repo /
                                                              "serial.json"),
             "--root", str(self.repo), *extra],
            capture_output=True, text=True, timeout=300,
            env={key: value for key, value in os.environ.items()
                 if key != getattr(quarantine, "ALONE_ENV", "BVH_SERIAL_RUN")})

    def test_a_committed_forged_record_is_refused_by_name(self):
        done = self.gate("--alone", str(self.forged), "--head", self.head)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "serial_run_tracked")

    def test_a_committed_record_is_never_read_by_default(self):
        done = self.gate()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        verdict = json.loads(done.stdout)["verdicts"][0]
        self.assertEqual((verdict["action"], verdict["code"]),
                         ("undecided", "serial_run_alone"))

    def test_the_governor_s_path_refuses_a_tracked_record_too(self):
        self.assertEqual(sprint_ab._serial_alone(
            self.forged, repo=self.repo, head=self.head), {})


class Governor(unittest.TestCase):
    """The A/B gate's own path: `_same_tree_flips` calls the same decision."""

    def arm(self, run_id, sha, result):
        return {"run_id": run_id, "sha": sha, "attempt": 1, "status": "complete",
                "tests": {"tests/test_quiet.py": {"result": result}}}

    def test_the_record_covers_the_flip_on_the_governor_s_path(self):
        left = self.arm(11, "a" * 40, "fail")
        right = self.arm(12, "a" * 40, "pass")
        runs = {"tests/test_quiet.py": alone("passed")}
        covered, open_flips = sprint_ab._same_tree_flips(
            left, right, "t1", alone_runs=runs, serial_entries=[entry()])
        self.assertEqual((covered, open_flips),
                         (["tests/test_quiet.py"], []))
        covered, open_flips = sprint_ab._same_tree_flips(
            left, right, "t1", serial_entries=[entry()],
            alone_runs={"tests/test_quiet.py": alone("failed")})
        self.assertEqual((covered, open_flips), ([], ["tests/test_quiet.py"]))

    def test_without_a_record_the_flip_stays_open(self):
        left = self.arm(21, "b" * 40, "fail")
        right = self.arm(22, "b" * 40, "pass")
        self.assertEqual(sprint_ab._same_tree_flips(
            left, right, "t1", alone_runs={}, serial_entries=[entry()]),
            ([], ["tests/test_quiet.py"]))

    def test_the_gate_reads_the_record_at_its_own_path(self):
        with tempfile.TemporaryDirectory(prefix="serial-path-") as scratch:
            path = Path(scratch) / "serial-run.json"
            path.write_text(json.dumps({"schema": serial_run.SCHEMA,
                                        "runs": {"tests/test_quiet.py":
                                                 alone("passed")}}),
                            encoding="utf-8")
            runs = sprint_ab._serial_alone(path)
            self.assertEqual(runs["tests/test_quiet.py"]["outcome"], "passed")
            self.assertEqual(sprint_ab._serial_alone(path.parent / "none.json"),
                             {})

    def test_the_default_run_is_what_the_flip_reads(self):
        left = self.arm(31, "c" * 40, "fail")
        right = self.arm(32, "c" * 40, "pass")
        original = sprint_ab._serial_alone
        sprint_ab._serial_alone = lambda path=None, repo=None, head=None, \
            list_path=None: {"tests/test_quiet.py": alone("passed")}
        try:
            covered, open_flips = sprint_ab._same_tree_flips(
                left, right, "t1", serial_entries=[entry()])
        finally:
            sprint_ab._serial_alone = original
        self.assertEqual((covered, open_flips),
                         (["tests/test_quiet.py"], []))


if __name__ == "__main__":
    unittest.main()
