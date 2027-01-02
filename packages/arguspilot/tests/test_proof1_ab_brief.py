#!/usr/bin/env python3
"""AB-1#4 (R17 for sprint 1): the pinned summary and the host's runs stand beside
the verdict -- and the brief says which verdict the sprint got.

The audit (recut rc-1) found the pinned block, the host rows and their order each
load-bearing, and the *verdict word under its heading* unproven: a rendering that
printed the heading and nothing under it stayed green. The gate prints the one
document a Done is read from, so the clause is judged there: the pinned check's
own saved summary, the host's attempts on the frozen head, and then -- under the
section named Verdict -- the verdict the compare reached.

Red when the gate's brief carries the heading and no verdict under it, or when
it prints the pinned summary or the run list somewhere else than beside it.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
_CORE = _REPO / "core"
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_CORE / "tests"))

import ab_acceptance_lib as lib  # noqa: E402

TOOL = _REPO / "packages" / "arguspilot" / "ab_verdict.py"
VERDICT_HEAD = "## Verdict"


def setUpModule():
    lib.shop()


def tearDownModule():
    lib.close_shop()


def sprint():
    """One honest sprint: a source change nothing the compare looks at."""
    shop = lib.shop()
    line = shop.line()
    line.pr(11, {lib.SOURCE: "def add():\n    return 2\n"})
    shop.flush()
    return lib.Evidence(line)


def gate(evidence):
    """Collect, then the shipped gate: the brief and the exit it answers."""
    collected = evidence.collect()
    assert not collected.exit, collected.stdout + collected.stderr
    brief = evidence.dir / "brief.md"
    done = subprocess.run(
        [sys.executable, "-B", str(TOOL), "gate",
         "--record", str(evidence.record), "--brief-out", str(brief)],
        capture_output=True, text=True, timeout=300,
        env={**lib.ENV, "PYTHONDONTWRITEBYTECODE": "1"})
    return done, brief.read_text(encoding="utf-8")


def section(text, head):
    """One section of the brief: from its heading to the next heading or the end."""
    start = text.rindex(head) + len(head)
    rest = text[start:]
    end = rest.find("\n## ")
    return rest[:end] if end != -1 else rest


class Brief(unittest.TestCase):
    """The one document: the pinned check, the host's runs, and the verdict."""

    def test_the_pinned_summary_and_the_host_runs_stand_beside_the_verdict(self):
        """Red: the brief prints a verdict without the two witnesses beside it."""
        evidence = sprint()
        done, text = gate(evidence)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        pinned = section(text, "## Pinned check (its own saved summary)")
        self.assertIn("run `8001` attempt 1", pinned)
        self.assertIn(evidence.head, pinned)
        self.assertIn("success", pinned)
        attempts = section(text, "## Attempts on the frozen head")
        self.assertIn("run `7001` CI attempt 1: completed / success", attempts)
        self.assertIn("run `8001` Pinned check attempt 1: completed / success",
                      attempts)
        self.assertLess(text.index("## Pinned check (its own saved summary)"),
                        text.rindex(VERDICT_HEAD),
                        "the pinned summary is printed below the verdict")

    def test_the_verdict_word_is_printed_under_its_own_heading(self):
        """Red: the heading is printed and the verdict the sprint got is not."""
        evidence = sprint()
        done, text = gate(evidence)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        tail = section(text, VERDICT_HEAD)
        spoken = [one for one in tail.splitlines() if one.strip()]
        self.assertEqual(spoken[0],
                         "NO OUTPUT CHANGE (no_output_change_or_none_declared)",
                         spoken)
        self.assertEqual(spoken[1], "exit 0", spoken)


if __name__ == "__main__":
    unittest.main()
