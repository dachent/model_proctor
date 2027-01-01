#!/usr/bin/env python3
"""CTL-5#4 and CTL-5#3 at the shipped commands.

CTL-5#4: "the earlier red run is never approved". The reader's objection was
that the pinned nodes asserted an action, never *which* red run got the answer:
a same-tree green is not a repair, while the same shape on another tree is. The
node below runs `quarantine.py --history` over one history holding both, and
asserts the verdict per test — so inverting the tree comparison swaps the two
answers and the equality names both.

CTL-5#3: "on a fixture target repo with parallel tests, a load-failed test moved
to the `serial` list by a commit runs alone in CI and decides there". The node
builds a real repository: commit C1 holds the test and commit C2 adds
`docs/controls/serial.json` with the entry naming C1 (the commit that carries
the test). The history says the test failed in a parallel run and passed on the
same tree; without the entry that is `same_tree_flip` (the control), with it the
shipped `serial_run.py` runs the one test alone on C1, and the gate reads that
record (`--alone`) and answers `serial_passed`.

Run: python -m unittest discover -s core/tests -p "test_proof3_quarantine.py" -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "core"
TESTS = CORE / "tests"
PACKAGE_TESTS = ROOT / "packages" / "arguspilot" / "tests"
for _path in (str(CORE), str(TESTS), str(PACKAGE_TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import test_bar_approval as approval_fixture  # noqa: E402

QUARANTINE = CORE / "quarantine.py"
SERIAL_RUN = CORE / "serial_run.py"
PY = sys.executable

ONE = "1" * 64
TWO = "2" * 64
TREE_A = "a" * 40
TREE_B = "b" * 40
SHA_A = "c" * 40
SHA_B = "d" * 40


def clean_env():
    import os
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PYTHON")}
    env.pop("BVH_SERIAL_RUN", None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, timeout=120)


def history(test, *, red_tree=TREE_A, green_tree=None):
    # a later commit on the same tree: the red and green runs are two commits,
    # so the retrigger rule (one commit, two run ids) does not answer first
    return {"tests": [{
        "test": test,
        "red": {"run_id": "run-11", "sha": SHA_A, "tree": red_tree,
                "outcome": "failed"},
        "green": {"run_id": "run-12", "sha": SHA_B,
                  "tree": green_tree or red_tree, "outcome": "passed"}}]}


class EarlierRedRun(unittest.TestCase):
    """CTL-5#4 through the shipped gate: which red run receives the answer."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-quarantine-"))
        self.addCleanup(__import__("shutil").rmtree, str(self.tmp), True)
        self.serial = self.tmp / "serial.json"
        self.serial.write_text("[]\n", encoding="utf-8")

    def decide(self, document):
        path = self.tmp / "history.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        done = subprocess.run(
            [PY, "-B", str(QUARANTINE), "--history", str(path),
             "--serial", str(self.serial), "--root", str(self.tmp)],
            capture_output=True, text=True, timeout=120, env=clean_env())
        self.assertIn(done.returncode, (0, 1), done.stdout[-800:])
        return done, json.loads(done.stdout)

    def test_a_same_tree_green_is_a_flip_and_another_tree_is_a_repair(self):
        document = history("t_one")
        document["tests"].append(history("t_two", green_tree=TREE_B)["tests"][0])
        done, report = self.decide(document)
        self.assertEqual(done.returncode, 1, report)
        answers = {one["test"]: (one["action"], one["code"])
                   for one in report["verdicts"]}
        self.assertEqual(answers, {
            # the earlier red run on this tree is not approved: the green on
            # the same tree is a flip the serial list has not decided
            "t_one": ("quarantine", "same_tree_flip"),
            # a green on another tree is the fix landing: allowed, and its own
            # red run is the one it repairs
            "t_two": ("allow", "repaired_on_another_tree")})
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "quarantined")

    def test_a_retrigger_of_the_same_commit_is_not_a_pass(self):
        # the same tree and the same commit, another run id: a retry is not the
        # earlier red run's approval either
        document = history("t_one")
        document["tests"][0]["green"]["sha"] = SHA_A
        document["tests"][0]["green"]["run_id"] = "run-13"
        _done, report = self.decide(document)
        self.assertEqual(report["verdicts"][0]["code"], "retrigger_not_a_pass")
        self.assertEqual(report["verdicts"][0]["action"], "quarantine")


class SerialListDecides(unittest.TestCase):
    """CTL-5#3: the load-failed test, the entry commit, the alone run."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-serial-"))
        self.addCleanup(__import__("shutil").rmtree, str(self.tmp), True)
        self.repo = self.tmp / "target"
        (self.repo / "tests").mkdir(parents=True)
        (self.repo / "tests" / "test_flaky.py").write_text(
            "import sys\nsys.exit(0)\n", encoding="utf-8")
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "fixture@example.invalid")
        git(self.repo, "config", "user.name", "fixture")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the flaky test")
        self.added = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        list_path = self.repo / "docs" / "controls" / "serial.json"
        list_path.parent.mkdir(parents=True)
        list_path.write_text(json.dumps([{
            "test": "tests/test_flaky.py", "ticket": "PROJ-1",
            "commit": self.added, "logs": [ONE, TWO],
            "reason": "fails only beside the parallel suite"}]),
            encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the serial list")
        self.head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def quarantine(self, serial, alone=None):
        path = self.tmp / "history.json"
        path.write_text(json.dumps(history("tests/test_flaky.py")),
                        encoding="utf-8")
        argv = [PY, "-B", str(QUARANTINE), "--history", str(path),
                "--serial", str(serial), "--root", str(self.repo),
                "--head", self.head]
        if alone is not None:
            argv += ["--alone", str(alone)]
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=180, env=clean_env())
        return done, json.loads(done.stdout)

    def test_the_commit_that_adds_the_entry_makes_the_alone_run_decide(self):
        # the control: the same history, no entry -- a same-tree flip
        empty = self.tmp / "empty-serial.json"
        empty.write_text("[]\n", encoding="utf-8")
        done, before = self.quarantine(empty)
        self.assertEqual(done.returncode, 1, before)
        self.assertEqual(before["verdicts"][0]["code"], "same_tree_flip")

        # the CI leg: the entry's own commit, that one test, alone
        record = self.tmp / "artifact" / "serial-run.json"
        leg = subprocess.run(
            [PY, "-B", str(SERIAL_RUN), "--repo", str(self.repo),
             "--list", "docs/controls/serial.json", "--out", str(record),
             "--command", json.dumps([PY, "-B", "{test}"]),
             "--head", self.head],
            capture_output=True, text=True, timeout=300, env=clean_env())
        self.assertEqual(leg.returncode, 0, leg.stdout[-800:] + leg.stderr[-800:])
        written = json.loads(record.read_text(encoding="utf-8"))
        row = written["runs"]["tests/test_flaky.py"]
        self.assertIs(row["run_alone"], True, row)
        self.assertEqual(row["sha"], self.added, row)
        self.assertEqual(row["outcome"], "passed", row)

        # the gate reads the list and the record: the entry decides there
        done, after = self.quarantine(
            self.repo / "docs" / "controls" / "serial.json", alone=record)
        self.assertEqual(done.returncode, 0, after)
        self.assertTrue(after["ok"], after)
        self.assertIsNone(after["code"], after)
        verdict = after["verdicts"][0]
        self.assertEqual((verdict["action"], verdict["code"]),
                         ("allow", "serial_passed"), verdict)
        self.assertEqual(verdict["ticket"], "PROJ-1", verdict)

    def test_the_alone_run_must_be_made_on_the_entry_s_commit(self):
        # the entry names C1; a record made on the list's commit is not its run
        record = self.tmp / "artifact" / "serial-run.json"
        record.parent.mkdir()
        record.write_text(json.dumps({
            "schema": "bvh.serial.run/1",
            "repo": {"head": self.head},
            "list": {"path": "x", "sha256": __import__("hashlib").sha256(
                (self.repo / "docs" / "controls" / "serial.json")
                .read_bytes()).hexdigest()},
            "runs": {"tests/test_flaky.py": {
                "run_id": "serial:other", "sha": self.head, "tree": TREE_B,
                "outcome": "passed", "run_alone": True}}}),
            encoding="utf-8")
        done, report = self.quarantine(
            self.repo / "docs" / "controls" / "serial.json", alone=record)
        self.assertEqual(done.returncode, 1, report)
        self.assertEqual(report["verdicts"][0]["code"],
                         "alone_run_other_commit")


if __name__ == "__main__":
    unittest.main()


class EarlierRedInTheBar(unittest.TestCase):
    """CTL-5#4 at the bar's own decision: the earlier failed run of this head.

    The reader's objection was that no assertion read an earlier run after the
    decision. The bar's evaluator (`packages/arguspilot/bar/bar_evaluator.py`,
    the function the governor's bar hook calls) is handed a host whose newest
    run of the head is green and whose earlier run of the same head failed; the
    verdict must name that earlier red run and approve nothing.
    """

    def test_an_earlier_red_run_of_the_same_head_is_never_approved(self):
        bed = approval_fixture.Bed(self)
        head = approval_fixture.HEAD
        bed.host.runs["run-a"] = ifc.RunView(
            "run-a", head, "failure", jobs=("suites:failure",),
            started_at="2026-12-24T09:00:00Z")
        read = bed.read()
        verdict = bed.verdict(read)
        self.assertIn("run_earlier_red", verdict.codes, verdict.as_dict())
        self.assertFalse(verdict.approved, verdict.as_dict())
