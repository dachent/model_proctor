"""The two wires P4 makes: a dry run's output stays in its sandbox (STO-1), and a
same-tree flip quarantines the gate (CTL-5).

Both are called on the shipped path — `run_lease.start`'s own output check and
`core/sprint_ab.compare`'s reference-vs-repeat — so the tests drive the function
the entry point drives, not a copy of the rule.
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "packages" / "arguspilot"))

import quarantine  # noqa: E402
import run_lease  # noqa: E402
import sprint_ab  # noqa: E402


class Sandbox(unittest.TestCase):
    def test_an_output_folder_inside_the_sandbox_is_taken(self):
        with tempfile.TemporaryDirectory(prefix="wire-box-") as scratch:
            box = Path(scratch) / "box"
            inside = box / "out"
            inside.mkdir(parents=True)
            self.assertEqual(run_lease._out(str(inside), str(box)),
                             inside.resolve())

    def test_an_output_folder_outside_the_sandbox_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="wire-box-") as scratch:
            box = Path(scratch) / "box"
            outside = Path(scratch) / "elsewhere"
            box.mkdir()
            outside.mkdir()
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease._out(str(outside), str(box))
        self.assertEqual(caught.exception.code, "sandbox_escape")

    def test_a_traversal_out_of_the_sandbox_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="wire-box-") as scratch:
            box = Path(scratch) / "box"
            box.mkdir()
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease._out(str(box / ".." / "box2"), str(box))
        self.assertEqual(caught.exception.code, "sandbox_escape")


def arm(run_id, sha, results):
    return {"run_id": run_id, "sha": sha, "attempt": 1, "status": "complete",
            "tests": {name: {"result": value} for name, value in results.items()}}


class Flip(unittest.TestCase):
    def test_a_red_then_green_test_on_one_tree_is_quarantined(self):
        left = arm(11, "a" * 40, {"t_one": "fail", "t_two": "pass"})
        right = arm(12, "a" * 40, {"t_one": "pass", "t_two": "pass"})
        covered, open_flips = sprint_ab._same_tree_flips(left, right, "b" * 40)
        self.assertEqual((covered, open_flips), ([], ["t_one"]))
        covered, open_flips = sprint_ab._same_tree_flips(
            left, right, "b" * 40, waived={"t_one": "github:comment:7"})
        self.assertEqual((covered, open_flips), (["t_one"], []))

    def test_a_test_green_twice_is_no_flip(self):
        left = arm(21, "c" * 40, {"t_one": "pass"})
        right = arm(22, "c" * 40, {"t_one": "pass"})
        self.assertEqual(sprint_ab._same_tree_flips(left, right, "d" * 40),
                         ([], []))

    def test_a_test_red_twice_is_no_flip_but_a_failure(self):
        left = arm(31, "e" * 40, {"t_one": "fail"})
        right = arm(32, "e" * 40, {"t_one": "fail"})
        self.assertEqual(sprint_ab._same_tree_flips(left, right, "f" * 40),
                         ([], []))

    def test_the_decision_is_the_shipped_one(self):
        verdict = quarantine.decide(
            "t_one",
            {"run_id": "11", "sha": "a" * 40, "tree": "b" * 40,
             "outcome": "failed"},
            {"run_id": "12", "sha": "a" * 40, "tree": "b" * 40,
             "outcome": "passed"},
            serial_entries=[])
        self.assertEqual(verdict["action"], "quarantine")
        self.assertEqual(verdict["code"], "retrigger_not_a_pass")


if __name__ == "__main__":
    unittest.main()
