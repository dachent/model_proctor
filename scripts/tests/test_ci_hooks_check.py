#!/usr/bin/env python3
"""T8-C item 3 — CTL-4: the hooks check, repeated in CI.

The plan's row: "hooksPath and seeded bad commit checked at start and pre-push;
CI repeats". The start and pre-push calls exist (`launch_gate.py`, `bar/manifest.py`);
CI had no step. `scripts/ci_hooks_check.py` is that step, and this is its test: a
scratch repository with a hook that refuses the seeded file passes, the same
repository with an empty hook is refused — through the shipped
`core/hooks_check.py`.

Take the `hook_empty` rule out of `hooks_check.check` and the empty half turns
red.
"""
import io
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
for _path in (str(_REPO / "scripts"), str(_REPO / "core")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ci_hooks_check  # noqa: E402


class Repeat(unittest.TestCase):
    def test_a_good_hook_passes_and_an_empty_one_is_refused(self):
        answer = ci_hooks_check.run()
        self.assertTrue(answer["ok"], answer)
        self.assertTrue(answer["good_hook_passes"], answer["answers"]["good"])
        self.assertTrue(answer["empty_hook_refused"], answer["answers"]["empty"])
        self.assertEqual(answer["answers"]["empty"]["code"], "hook_empty",
                         answer["answers"]["empty"])

    def test_a_hook_that_refuses_nothing_makes_the_repeat_fail(self):
        """The seed: the repeat refuses when its own check does."""
        answer = ci_hooks_check.run(None, "#!/bin/sh\nexit 0\n")
        self.assertFalse(answer["ok"], answer)
        self.assertEqual(answer["code"], "hook_did_not_refuse", answer)

    def test_the_ci_workflow_runs_it(self):
        workflow = (_REPO / ".github" / "workflows" / "ci.yml").read_text(
            encoding="utf-8")
        self.assertIn("scripts/ci_hooks_check.py", workflow,
                      "the CI step that repeats the hooks check")

    def test_an_unknown_argument_is_refused_with_a_usage_line(self):
        """neon finding 12a: an unknown flag was taken for good, exit 0."""
        done = subprocess.run(
            [sys.executable, str(_REPO / "scripts" / "ci_hooks_check.py"),
             "--no-such-argument-xyz"],
            cwd=str(_REPO), capture_output=True, text=True, timeout=900)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("usage", (done.stdout + done.stderr).lower())


if __name__ == "__main__":
    unittest.main()
