#!/usr/bin/env python3
"""AB-1#8 (R24) on the shipped compare: a lost runner is INCOMPLETE and repeated.

The audit (recut rc-1) found the named class accepting a saved repeat and
rejecting a saved repeat after a test failure, with every attempt supplied in
advance, and never observing the comparator's own answer to a run the runner
lost: an INCOMPLETE that names the workflow and asks for the repeat, the repeat
counting once it exists, and a failure that is not that answer.

Each scene is one sprint's evidence, judged by `core/sprint_ab.py collect` and
`compare` as processes: the brief's "Attempts on the frozen head" rows are the
record the clause asks for, and the verdict is what the run is told.

Red when a lost runner is measured as a result instead of asked for again
(`runner_lost`), or when a repeat after a failure passes.
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

import ab_acceptance_lib as lib  # noqa: E402

PASS, FAIL, NO_CHANGE = "PASS", "FAIL", "NO OUTPUT CHANGE"
NOT_MEASURED, INCOMPLETE = "NOT_MEASURED", "INCOMPLETE"
EXITS = {PASS: 0, NO_CHANGE: 0, FAIL: 1, NOT_MEASURED: 3, INCOMPLETE: 3}

_LINE = []


def setUpModule():
    shop = lib.shop()
    line = shop.line()
    line.pr(11, {lib.SOURCE: "def add():\n    return 2\n"})
    _LINE.append(line)
    shop.flush()


def tearDownModule():
    lib.close_shop()


def sprint(*states):
    """One sprint whose counted CI workflow ran exactly these attempts.

    `states` are the host's words for attempt 1, 2, ...; the candidate names the
    last one, and the pinned check stands green on the frozen head. The attempts
    are the whole run list, as the host saved it.
    """
    one = lib.Evidence(_LINE[0]).host(
        lib.host_run(7001, lib.CI, *states, start=2),
        lib.host_run(8001, lib.PINNED, "success", start=1))
    one.b["attempt"] = len(states)
    return one


def judged(one):
    return one.go()


class Lost(unittest.TestCase):
    """R24: the runner, the network or the setup lost the attempt, not the code."""

    def verdict(self, out, wanted, reason=None):
        self.assertEqual(out.verdict, wanted, str(out))
        self.assertEqual(out.exit, EXITS[wanted], str(out))
        if reason:
            self.assertEqual(out.reason, reason, str(out))
        return out

    def test_a_sprint_whose_only_attempt_was_lost_is_incomplete_and_named(self):
        """Red: no test result at all is read as a measured sprint."""
        out = self.verdict(judged(sprint("cancelled")), INCOMPLETE, "runner_lost")
        self.assertIn(lib.CI, out.text,
                      "the workflow whose attempt was lost is not named")
        # the lost attempt is recorded in the brief beside the verdict
        self.assertIn("run `7001` CI attempt 1: completed / cancelled", out.text)

    def test_the_repeat_after_a_lost_runner_counts_and_the_loss_is_recorded(self):
        """Red: the repeat is not read, or the lost attempt is dropped from the record."""
        out = self.verdict(judged(sprint("cancelled", "success")), NO_CHANGE)
        self.assertIn("run `7001` CI attempt 1: completed / cancelled", out.text)
        self.assertIn("run `7001` CI attempt 2: completed / success", out.text)
        self.assertIn("| the counted B run | `7001` attempt 2 |", out.text)

    def test_a_failed_test_is_a_failure_and_not_an_attempt_to_repeat(self):
        """Red: a red test is repeated until it passes, or counted as a lost run."""
        self.verdict(judged(sprint("failure")), FAIL, "b_failed")
        flip = self.verdict(judged(sprint("failure", "success")), FAIL,
                            "same_tree_flip")
        self.assertIn("run `7001` CI attempt 1: completed / failure", flip.text)
        self.assertIn("run `7001` CI attempt 2: completed / success", flip.text)

    def test_the_fourth_lost_attempt_is_no_measurement_at_all(self):
        """Red: `lost` becomes the word for running it as often as needed."""
        out = judged(sprint("cancelled", "cancelled", "timed out", "null",
                            "success"))
        self.verdict(out, NOT_MEASURED, "attempts_exhausted")


if __name__ == "__main__":
    unittest.main()
