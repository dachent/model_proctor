#!/usr/bin/env python3
"""What a run must hold, and what one attempt of it is worth (G1, G4).

`results_short` is the whole of G1: the suites are the manifest's plus that arm's
own baseline's, a suite the baseline does not have is expected with 0, and every
test file that holds a test needs a result in it. `attempt_state` is the whole of
G4's answer per attempt: unfinished, a red test step (in any job), success, a
failure, or a lost runner. Neither raises a code of its own.

Python 3.10, standard library only.
"""
from __future__ import annotations

from typing import Any, Dict, List, Sequence

from ab_table import results_of


def suite_of(path: str) -> str:
    if "/tests/" in path:
        return path.rsplit("/tests/", 1)[0] + "/tests"
    if path.startswith("tests/"):
        return "tests"
    return ""


def results_short(arm: str, run: Dict[str, Any], files: Dict[str, str],
                  counts: Dict[str, int], manifest: Dict[str, Any],
                  with_tests: Sequence[str]) -> List[str]:
    """What this arm's own tree says the run must hold (G1)."""
    out: List[str] = []
    tests = results_of(run)
    seen = {name.split("::", 1)[0] for name in tests}
    for name in sorted(tests):
        path = name.split("::", 1)[0]
        if path not in files:
            out.append("%s: `%s` is not at this arm's revision" % (arm, path))
    for path in with_tests:
        if path not in seen:
            out.append("%s: `%s` has no result in this arm" % (arm, path))
    for suite in sorted(set(manifest.get("suites") or []) | set(counts)):
        expected = counts.get(suite, 0)
        got = sum(1 for name in tests
                  if suite_of(name.split("::", 1)[0]) == suite)
        if got != expected:
            out.append("%s: suite `%s` has %d results, its tree expects %d"
                       % (arm, suite, got, expected))
    return out


def attempt_state(one: Dict[str, Any]) -> str:
    """success / failed / lost / unfinished, from the host's own facts (R3, G4)."""
    status = one.get("status")
    conclusion = one.get("conclusion")
    step_ok = one.get("step_status") == "completed" and \
        one.get("step_conclusion") in ("success", "failure")
    if status != "completed":
        return "unfinished"
    if one.get("step_conclusion") == "failure" and step_ok:
        return "failed"                 # a red test step in any job is red
    if conclusion is None:
        return "lost"
    if conclusion == "success":
        return "success" if (one.get("step_status") == "completed"
                             and one.get("step_conclusion") == "success") else "lost"
    if conclusion == "failure":
        return "failed" if step_ok else "lost"
    return "lost"
