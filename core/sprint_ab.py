#!/usr/bin/env python3
"""The sprint A/B compare (plan 4.3 S11-inc R13/R14, AB-1).

**Validate the whole record first, then judge.** Every fact a verdict needs is
required: a missing key, an empty list, a value outside its closed list, a
contradiction or a self-declared fact gives **no verdict** (or NOT_MEASURED),
never PASS, NO OUTPUT CHANGE or COMPLETE. The rules, in the order the row states
them:

* **Two directions, over results and files.** A test of A that is gone from B,
  whose file hash differs, or whose B result is not `pass` (a fail, a skip, an
  error, a null) is a change; declared, it is listed by name, undeclared it is a
  FAIL. A declared added or changed test must pass in B. The same for output
  paths.
* **The noise floor.** A test or path that differs between A and its repeat (or
  exists in only one of them) is NOT_MEASURED for that item -- never dropped --
  and the verdict stays NOT_MEASURED unless the item carries the owner's waiver.
  A waiver names an item that is actually not measured, with a non-empty source,
  and covers no dropped, added, changed or failing item.
* **No verdict** for a stale A, an unattributed commit, a failed shared-state
  restore, a record whose runs are not complete, a red A, a repeat that reuses
  A's run id or another tree, an attempt that is not on the frozen head or not
  the candidate, more lost attempts than the plan allows, and a run without
  manifest, tests or commits.
* **A flip is not a pass.** Any disagreement between complete attempts on one
  tree -- green then red, red then green -- is a same-tree flip: FAIL, and the
  gate is quarantined (CTL-5).
* **The planted difference is computed.** For every path of the pre-registered
  manifest the record carries the base hash, the planted hash and what the
  compare observed; the check compares them. A path not carried, or a value that
  is not a hash triple, is NOT_MEASURED or no verdict.
* **R17.** The pinned check's own summary and the host's run list stand beside
  the verdict; a failure or a disagreement is a FAIL, and absent evidence is no
  verdict.
* **The brief's change list comes from `git diff base..head`**; without that leg
  the verdict is NOT_MEASURED.

The record is written through the frozen tables (`ab_runs`, `ab_verdicts`,
`ab_items`, `waivers`, opened with `state_schema.open_control`) and the ledger
event through the frozen `Ledger.append` call, which the caller supplies: P02's
implementation lands in parallel, and the tests use the bench in
`core/tests/sqlite_doubles.py`. **Every attempt goes into `ab_runs`, the failed
and the lost ones included**, and a second verdict for the same A run, the same B
run or the same tree pair is refused.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import contract_suite
import interfaces as ifc
import state_schema as schema

NO_VERDICT = None

#: Closed lists. A value outside one is a record problem, not a finding.
RUN_STATUSES = ("complete", "incomplete", "failed", "aborted")
ATTEMPT_STATUSES = ("complete", "incomplete")
CONCLUSIONS = ("green", "failed")
TEST_RESULTS = ("pass", "fail", "skipped", "error")
PINNED_CONCLUSIONS = ("success", "failure")
HOST_CONCLUSIONS = ("success", "failure")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
HEX = re.compile(r"^[0-9a-f]{8,64}$")

#: The result vocabulary of the frozen `ab_items` table.
SAME, CHANGED, MISSING, NOT_MEASURED_ITEM, ADDED = (
    "same", "changed", "missing", "not_measured", "added")

#: The plan's cap on an attempt lost to the runner, the network or the setup.
MAX_LOST_ATTEMPTS = 3


class AbRefused(RuntimeError):
    """A record, a write or an input the compare refuses; `code` names why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class Result:
    record: Dict[str, Any]
    verdict: Optional[str]
    reason: str = ""
    notes: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    items: Dict[str, str] = field(default_factory=dict)
    undeclared: List[str] = field(default_factory=list)
    missing_declared: List[str] = field(default_factory=list)
    declared: List[Dict[str, Any]] = field(default_factory=list)
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    planted_checked: bool = False
    quarantined: bool = False
    waived: Dict[str, str] = field(default_factory=dict)
    diff: Optional[Dict[str, str]] = None

    def listed_by_name(self) -> List[str]:
        return ["%s (PR #%s, %s)" % (row["name"], row["pr"], row["kind"])
                for row in self.declared]

    def brief(self) -> str:
        """The sprint brief: the record, the diff, the checks, then the verdict."""
        data = self.record
        lines = ["# Sprint %s A/B brief" % (data.get("sprint") or "?"), ""]
        reference = data.get("reference") or {}
        candidate = data.get("candidate") or {}
        lines += ["| item | value |", "|---|---|",
                  "| tree A ran on | `%s` |" % reference.get("tree_sha"),
                  "| `main`'s tree at admission | `%s` |"
                  % (data.get("admission") or {}).get("main_tree_sha"),
                  "| frozen head | `%s` |" % candidate.get("frozen_head"),
                  "| the counted B run | `%s` |" % candidate.get("run_id")]
        prs = data.get("prs") or []
        lines.append("| ordered step PRs | %s |" % (", ".join(
            "#%s `%s`" % (pr.get("number"), str(pr.get("merge_sha"))[:7])
            for pr in prs) or "none"))
        lines.append("")
        lines.append("## Changes from `git diff base..head` (R14)")
        if self.diff is None:
            lines.append("- the diff leg was not run: no verdict")
        elif not self.diff:
            lines.append("- the diff is empty")
        else:
            for path, status in sorted(self.diff.items()):
                lines.append("- `%s` (%s)" % (path, status))
        lines.append("")
        lines.append("## Attempts on the frozen head")
        for attempt in self.attempts or data.get("attempts") or []:
            lines.append("- `%s` head `%s` tree `%s`: %s / %s"
                         % (attempt.get("run_id"), str(attempt.get("head"))[:7],
                            str(attempt.get("tree_sha"))[:7],
                            attempt.get("status"), attempt.get("conclusion")))
        lines.append("")
        lines.append("## Pinned check and the host's runs (R17)")
        pinned = data.get("pinned_check") or {}
        lines.append("- pinned check: %s (%s)" % (pinned.get("summary", "absent"),
                                                  pinned.get("conclusion", "?")))
        for path in pinned.get("changed") or []:
            lines.append("- pinned check, changed test file: `%s`" % path)
        for path in pinned.get("deleted") or []:
            lines.append("- pinned check, deleted test file: `%s`" % path)
        for run in data.get("host_runs") or []:
            lines.append("- host run `%s` on `%s`: %s"
                         % (run.get("run_id"), str(run.get("sha"))[:7],
                            run.get("conclusion")))
        lines.append("")
        lines.append("## Declared changes (by name)")
        if self.declared:
            for row in self.declared:
                lines.append("- `%s` (%s, PR #%s)" % (row["name"], row["kind"],
                                                      row["pr"]))
        else:
            lines.append("- none declared")
        if self.undeclared:
            lines += ["", "## Undeclared changes"]
            for name in self.undeclared:
                lines.append("- `%s`" % name)
        if self.missing_declared:
            lines += ["", "## Declared but absent from B"]
            for name in self.missing_declared:
                lines.append("- `%s`" % name)
        if self.items:
            lines += ["", "## Per-item results"]
            for path, item in sorted(self.items.items()):
                if item != SAME:
                    lines.append("- `%s`: %s" % (path, item))
        if self.waived:
            lines += ["", "## Waived items (per item, never carried over)"]
            for item, source in sorted(self.waived.items()):
                lines.append("- `%s`: waived by the owner, source `%s`"
                             % (item, source))
        history = data.get("history") or {}
        if history.get("last_runs_ended_well") is False:
            lines += ["", "## Named before the sprint",
                      "- the project's last runs did not end well: %s"
                      % history.get("detail", "no detail recorded")]
        for problem in self.problems:
            lines.append("- record problem: %s" % problem)
        for note in self.notes:
            lines.append("- %s" % note)
        lines += ["", "## Verdict", "",
                  "%s%s" % (self.verdict or "NO VERDICT",
                            " (%s)" % self.reason if self.reason else "")]
        if self.quarantined:
            lines.append("The gate is quarantined: a flip on one tree is not a "
                         "pass (CTL-5).")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Reading and validating the record


def _load_record(source) -> Dict[str, Any]:
    if isinstance(source, dict):
        return source
    path = Path(source)
    if not path.is_file():
        raise AbRefused("record_missing", str(path))
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AbRefused("record_unreadable", f"{path}: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise AbRefused("record_unreadable", f"{path}: not an object")
    return data


def _sha(value) -> bool:
    return isinstance(value, str) and bool(SHA40.match(value))


def _nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _run_problems(name: str, run, allow_missing_result: bool = False) -> List[str]:
    out = []
    if not isinstance(run, dict):
        return [f"{name} is not an object"]
    for key in ("run_id", "tree_sha", "status", "tests", "paths"):
        if key not in run:
            out.append(f"{name}.{key} is missing")
    if not _nonempty(run.get("run_id")):
        out.append(f"{name}.run_id is empty")
    if not _sha(run.get("tree_sha")):
        out.append(f"{name}.tree_sha is not a commit sha")
    if run.get("status") not in RUN_STATUSES:
        out.append(f"{name}.status {run.get('status')!r} is not one of "
                   f"{RUN_STATUSES}")
    tests = run.get("tests")
    if not isinstance(tests, dict) or not tests:
        out.append(f"{name}.tests is empty or not an object: zero tests is no "
                   f"evidence")
    else:
        for test, value in tests.items():
            if not isinstance(value, dict):
                out.append(f"{name}.tests[{test}] is not an object")
                continue
            result = value.get("result")
            if result is None and allow_missing_result:
                pass          # a missing result in B is a finding, not a typo
            elif result not in TEST_RESULTS:
                out.append(f"{name}.tests[{test}].result {result!r} is not one of "
                           f"{TEST_RESULTS}")
            if not HEX.match(str(value.get("file_sha") or "")):
                out.append(f"{name}.tests[{test}].file_sha is absent or not a hash")
    paths = run.get("paths")
    if not isinstance(paths, dict) or not paths:
        out.append(f"{name}.paths is empty or not an object: no manifest is not "
                   f"reportable")
    else:
        for path, value in paths.items():
            if not HEX.match(str(value or "")):
                out.append(f"{name}.paths[{path}] is not a hash")
    return out


def _planted_problems(run, name: str) -> List[str]:
    out = []
    if not isinstance(run, dict):
        return out
    planted = run.get("planted")
    paths = run.get("paths") if isinstance(run.get("paths"), dict) else {}
    if not isinstance(planted, dict):
        return [f"{name}.planted is missing: the planted difference is what the "
                f"compare must find"]
    for path in paths:
        record = planted.get(path)
        if not isinstance(record, dict) or not all(
                key in record for key in ("base", "planted", "observed")):
            out.append(f"{name}.planted[{path}] is not a "
                       f"{{base, planted, observed}} record")
            continue
        new_in_b = path not in (run.get("paths") or {})
        for key in ("planted", "observed"):
            if not HEX.match(str(record[key] or "")):
                out.append(f"{name}.planted[{path}].{key} is not a hash")
        base = record.get("base")
        if base is None and new_in_b:
            continue
        if not HEX.match(str(base or "")):
            out.append(f"{name}.planted[{path}].base is not a hash")
    return out


def validate(data) -> List[str]:
    """Every problem that keeps the record from a verdict, in one list."""
    problems: List[str] = []
    if not _nonempty(data.get("sprint")):
        problems.append("sprint is empty")
    admission = data.get("admission")
    if not isinstance(admission, dict):
        problems.append("admission is missing")
    elif not _sha(admission.get("main_tree_sha")):
        problems.append("admission.main_tree_sha is absent: a stale A can not be "
                        "told from a valid one")

    reference = data.get("reference")
    repeat = data.get("repeat")
    candidate = data.get("candidate")
    problems += _run_problems("reference", reference)
    if repeat is None:
        problems.append("repeat is missing: the noise floor is required")
    else:
        problems += _run_problems("repeat", repeat)
    problems += _run_problems("candidate", candidate,
                              allow_missing_result=True)
    if problems:
        return problems

    for name in ("reference", "repeat", "candidate"):
        if data[name].get("status") != "complete":
            problems.append(f"{name}.status is {data[name]['status']!r}: only a "
                            f"complete run is a fact")
    bad = sorted(test for test, value in data["reference"]["tests"].items()
                 if value.get("result") != "pass")
    if bad:
        problems.append(f"reference is not a green baseline: {bad[:3]}")
    if repeat["run_id"] == reference["run_id"]:
        problems.append("repeat.run_id is the reference's own run id")
    if repeat["tree_sha"] != reference["tree_sha"]:
        problems.append("repeat.tree_sha is another tree than the reference's")
    for test, value in reference["tests"].items():
        other = repeat["tests"].get(test)
        if other is not None and other.get("file_sha") != value.get("file_sha"):
            problems.append(f"repeat.tests[{test}].file_sha differs on the same "
                            f"tree")
    if reference["tree_sha"] != admission["main_tree_sha"]:
        problems.append("stale_a: A ran on another tree than main's at admission")

    problems += _planted_problems(reference, "reference")

    if not _sha(candidate.get("frozen_head")):
        problems.append("candidate.frozen_head is absent or not a commit sha")

    attempts = data.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        problems.append("attempts is empty: the B run is not recorded")
        attempts = []
    seen = set()
    for index, attempt in enumerate(attempts):
        if not isinstance(attempt, dict):
            problems.append(f"attempts[{index}] is not an object")
            continue
        if not _nonempty(attempt.get("run_id")):
            problems.append(f"attempts[{index}].run_id is empty")
        if not _sha(attempt.get("head")):
            problems.append(f"attempts[{index}].head is not a commit sha")
        elif attempt.get("head") != candidate.get("frozen_head"):
            problems.append(f"attempts[{index}] is on another head than the "
                            f"frozen head")
        if not _sha(attempt.get("tree_sha")):
            problems.append(f"attempts[{index}].tree_sha is not a commit sha")
        if attempt.get("status") not in ATTEMPT_STATUSES:
            problems.append(f"attempts[{index}].status {attempt.get('status')!r} "
                            f"is not one of {ATTEMPT_STATUSES}")
        if attempt.get("conclusion") not in CONCLUSIONS:
            problems.append(f"attempts[{index}].conclusion "
                            f"{attempt.get('conclusion')!r} is not one of "
                            f"{CONCLUSIONS}")
        if attempt.get("run_id") in seen:
            problems.append(f"attempts[{index}].run_id is used twice")
        seen.add(attempt.get("run_id"))
    if attempts and candidate.get("run_id") not in seen:
        problems.append("the candidate run is not among the attempts")
    counted = next((attempt for attempt in attempts
                    if attempt.get("run_id") == candidate.get("run_id")), None)
    if counted is not None and counted.get("tree_sha") != candidate.get("tree_sha"):
        problems.append("the candidate run's tree is not the attempt's tree")

    commits = data.get("commits")
    if not isinstance(commits, list) or not commits:
        problems.append("commits is empty: the frozen head's history is not recorded")
        commits = []
    else:
        for index, sha in enumerate(commits):
            if not _sha(sha):
                problems.append(f"commits[{index}] is not a commit sha")
        if candidate.get("frozen_head") not in commits:
            problems.append("commits does not hold the frozen head")

    prs = data.get("prs")
    if not isinstance(prs, list) or not prs:
        problems.append("prs is empty: nothing declares a change and no commit "
                        "can be attributed")
    else:
        for index, pr in enumerate(prs):
            if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
                problems.append(f"prs[{index}] has no number")
                continue
            if not (_sha(pr.get("merge_sha")) or _sha(pr.get("head_sha"))):
                problems.append(f"prs[{index}] names no merge or head sha")
            declared = pr.get("declared")
            if not isinstance(declared, dict):
                problems.append(f"prs[{index}].declared is not an object")
                continue
            for key in ("tests_added", "tests_changed", "tests_removed", "outputs"):
                value = declared.get(key, [])
                if not isinstance(value, list) or not all(
                        isinstance(item, str) and item for item in value):
                    problems.append(f"prs[{index}].declared.{key} is not a list "
                                    f"of names")

    pinned = data.get("pinned_check")
    if not isinstance(pinned, dict) or not pinned:
        problems.append("pinned_check is absent or empty")
    else:
        if pinned.get("conclusion") not in PINNED_CONCLUSIONS:
            problems.append("pinned_check.conclusion is not one of "
                            f"{PINNED_CONCLUSIONS}")
        if not _nonempty(pinned.get("summary")):
            problems.append("pinned_check.summary is empty")
        for key in ("changed", "deleted"):
            if pinned.get(key) is None or not isinstance(pinned.get(key), list):
                problems.append(f"pinned_check.{key} is missing")

    host_runs = data.get("host_runs")
    if not isinstance(host_runs, list) or not host_runs:
        problems.append("host_runs is empty: the host's own run list is evidence")
        host_runs = []
    for index, run in enumerate(host_runs):
        if not isinstance(run, dict) or not _sha(run.get("sha")):
            problems.append(f"host_runs[{index}] has no sha")
            continue
        if run.get("conclusion") not in HOST_CONCLUSIONS:
            problems.append(f"host_runs[{index}].conclusion "
                            f"{run.get('conclusion')!r} is not one of "
                            f"{HOST_CONCLUSIONS}")

    restore = ((data.get("shared_state") or {}).get("restore") or {})
    if restore.get("ok") is not True:
        problems.append("restore_failed: the shared state was not restored before "
                        "B (%s)" % (restore.get("detail") or "no verify record"))

    derived = data.get("derived")
    if derived is not None and (not isinstance(derived, dict) or not all(
            HEX.match(str(value or "")) for value in derived.values())):
        problems.append("derived is not a {path: hash} object")
    for index, regen in enumerate(data.get("regenerations") or []):
        if not isinstance(regen, dict):
            problems.append(f"regenerations[{index}] is not an object")
            continue
        if not _sha(regen.get("sha")) or not _sha(regen.get("parent_sha")):
            problems.append(f"regenerations[{index}] names no sha or parent_sha")
        paths = regen.get("paths")
        if not isinstance(paths, dict) or not paths or not all(
                HEX.match(str(value or "")) for value in paths.values()):
            problems.append(f"regenerations[{index}].paths is not a {path: hash} "
                            f"object")
    history = data.get("history")
    if history is not None:
        if not isinstance(history, dict) or not isinstance(
                history.get("last_runs_ended_well"), bool):
            problems.append("history.last_runs_ended_well is not a boolean: an "
                            "unknown history is not a good one")
    return problems


# ---------------------------------------------------------------------------
# The diff leg


def changes_from_git(record) -> Optional[Dict[str, str]]:
    """`git diff --name-status base..head` in the record's repository."""
    repo = record.get("repo")
    if not isinstance(repo, dict):
        return None
    path = repo.get("path")
    base, head = repo.get("base_ref"), repo.get("head_ref")
    if not (isinstance(path, str) and path and isinstance(base, str) and base
            and isinstance(head, str) and head):
        raise AbRefused("diff_unreadable", "repo needs path, base_ref and head_ref")
    try:
        run = subprocess.run(["git", "-C", path, "diff", "--name-status",
                              "%s..%s" % (base, head)],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AbRefused("diff_unreadable", f"{type(exc).__name__}") from None
    if run.returncode != 0:
        raise AbRefused("diff_unreadable",
                        f"git exit {run.returncode}: {run.stderr.strip()[:200]}")
    out: Dict[str, str] = {}
    for line in run.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            out[parts[-1].strip()] = parts[0].strip()
    return out


# ---------------------------------------------------------------------------
# The judgement


def preflight(data) -> List[Dict[str, str]]:
    """What has to be named before the sprint starts, not at admission."""
    notes = []
    history = data.get("history") or {}
    if isinstance(history, dict) and history.get("last_runs_ended_well") is False:
        notes.append({"code": "last_runs_not_good",
                      "detail": history.get("detail",
                                            "the project's last runs did not end "
                                            "well")})
    return notes


def _test_file(key: str) -> str:
    return key.split("::", 1)[0]


def _manifest_hash(run: Dict[str, Any]) -> str:
    payload = json.dumps({"tests": run.get("tests", {}),
                          "paths": run.get("paths", {})},
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _declarations(data) -> List[Dict[str, Any]]:
    out = []
    for pr in data.get("prs", []):
        declared = pr.get("declared") or {}
        for kind in ("tests_added", "tests_changed", "tests_removed", "outputs"):
            for name in declared.get(kind) or []:
                out.append({"pr": pr.get("number"), "kind": kind, "name": name})
    return out


def _attribution(data) -> Dict[str, str]:
    """Every commit of the frozen head, and what attributes it (R15)."""
    out: Dict[str, str] = {}
    for pr in data.get("prs", []):
        for key in ("merge_sha", "head_sha"):
            if pr.get(key):
                out[pr[key]] = "pr:%s" % pr.get("number")
    for merge in data.get("batch", {}).get("merges") or [] if isinstance(
            data.get("batch"), dict) else []:
        if not isinstance(merge, dict):
            continue
        composed = merge.get("composed_head") or merge.get("merge_sha")
        prs = merge.get("prs")
        if _sha(merge.get("merge_sha")) and _sha(composed) and \
                isinstance(prs, list) and prs:
            out[merge["merge_sha"]] = "batch"
    derived = data.get("derived") or {}
    for regen in data.get("regenerations") or []:
        if not isinstance(regen, dict):
            continue
        paths = regen.get("paths") or {}
        if not paths:
            continue
        if set(paths) <= set(derived) and all(
                derived[path] == value for path, value in paths.items()):
            out[regen["sha"]] = "regeneration"
    return out


def _planted_findings(reference: Dict[str, Any],
                      candidate: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Did the compare find the planted difference in every manifest path?"""
    manifest = set(reference.get("paths", {})) | set(candidate.get("paths", {}))
    untried = []
    for path in sorted(manifest):
        record = (reference.get("planted") or {}).get(path)
        base = reference.get("paths", {}).get(path)
        if not isinstance(record, dict):
            untried.append(path)
            continue
        if record.get("base") != base:
            untried.append(path)
        elif record.get("planted") == record.get("base"):
            untried.append(path)
        elif record.get("observed") != record.get("planted"):
            untried.append(path)
    return (not untried), untried


def _new_output(declared_paths, paths_a, paths_b):
    return {path for path in declared_paths if path in paths_b and path not in paths_a}


def compare(data, waivers: Optional[Dict[str, str]] = None) -> Result:
    """One verdict, or none; `waivers` maps an item to its owner source id."""
    data = _load_record(data)
    result = Result(record=data, verdict=NO_VERDICT)
    result.notes.extend(note["detail"] for note in preflight(data))
    result.waived = dict(waivers or {})

    problems = validate(data)
    if problems:
        result.problems = problems
        result.reason = ("stale_a" if any(p.startswith("stale_a") for p in problems)
                         else "restore_failed" if any(
                             p.startswith("restore_failed") for p in problems)
                         else "record_invalid")
        return result

    reference, repeat, candidate = (data["reference"], data["repeat"],
                                    data["candidate"])
    attempts = data["attempts"]
    if not all(_nonempty(source) for source in result.waived.values()):
        result.problems.append("a waiver carries no owner source id")
        result.reason = "invalid_waiver"
        return result

    # The diff leg (R14): the brief's change list is the base-to-head diff.
    try:
        result.diff = changes_from_git(data)
    except AbRefused as exc:
        result.problems.append(f"{exc.code}: {exc.detail}")
        result.reason = "diff_unreadable"
        return result
    if result.diff is None:
        result.verdict = "NOT_MEASURED"
        result.reason = "diff_missing"
        result.notes.append("the record names no repository: the brief's change "
                            "list can not be read from git diff base..head")
        return result

    # Every commit belongs to a step PR, a recorded batch or a regeneration.
    attribution = _attribution(data)
    for sha in data["commits"]:
        if sha not in attribution:
            result.problems.append("unattributed_commit: %s" % sha)
            result.reason = "unattributed_commit"
            return result
    if candidate["frozen_head"] not in attribution:
        result.problems.append("the frozen head belongs to no step PR")
        result.reason = "unattributed_commit"
        return result

    # The attempts: one tree, one conclusion, and the candidate among them.
    starred = [attempt for attempt in attempts
               if attempt["head"] == candidate["frozen_head"]
               and attempt["tree_sha"] == candidate["tree_sha"]]
    complete = [a for a in starred if a["status"] == "complete"]
    lost = [a for a in starred if a["status"] != "complete"]
    result.attempts = attempts
    if len(lost) > MAX_LOST_ATTEMPTS:
        result.problems.append("%d lost attempts, the plan allows %d"
                               % (len(lost), MAX_LOST_ATTEMPTS))
        result.reason = "attempts_exhausted"
        return result
    conclusions = {a["conclusion"] for a in complete}
    if len(conclusions) > 1:
        result.verdict = "FAIL"
        result.reason = "same_tree_flip"
        result.quarantined = True
        result.notes.append("attempts on one tree disagree (%s): a same-tree flip "
                            "is not a pass" % ", ".join(
                                "%s/%s" % (a["run_id"], a["conclusion"])
                                for a in complete))
        return result
    if complete and conclusions == {"failed"}:
        result.verdict = "FAIL"
        result.reason = "b_failed"
        return result

    # R17: the host's runs and the pinned check.
    known = {candidate["frozen_head"]} | {pr.get("merge_sha")
                                          for pr in data["prs"]} | {
        attempt["head"] for attempt in attempts}
    for run in data["host_runs"]:
        if run["sha"] not in known:
            result.verdict = "FAIL"
            result.reason = "pinned_disagreement"
            result.notes.append("host run `%s` is for another tree"
                                % run.get("run_id"))
            return result
        if run["conclusion"] != "success":
            result.verdict = "FAIL"
            result.reason = "pinned_disagreement"
            result.notes.append("host run `%s` on the frozen head failed"
                                % run.get("run_id"))
            return result
    pinned = data["pinned_check"]
    if pinned["conclusion"] != "success":
        result.verdict = "FAIL"
        result.reason = "pinned_check_failed"
        return result
    if re.match(r"\s*FAIL", pinned["summary"]):
        result.problems.append("pinned_check.summary says FAIL while its "
                               "conclusion says success")
        result.reason = "record_invalid"
        return result

    # Tests and paths, both directions, results included.
    tests_a, tests_b = reference["tests"], candidate["tests"]
    paths_a, paths_b = reference["paths"], candidate["paths"]
    tests_r, paths_r = repeat["tests"], repeat["paths"]
    declared = _declarations(data)
    result.declared = declared
    added = {row["name"] for row in declared if row["kind"] == "tests_added"}
    changed = {row["name"] for row in declared if row["kind"] == "tests_changed"}
    removed = {row["name"] for row in declared if row["kind"] == "tests_removed"}
    outputs = {row["name"] for row in declared if row["kind"] == "outputs"}

    failing_b = sorted(name for name, value in tests_b.items()
                       if value["result"] != "pass")
    if failing_b:
        result.verdict = "FAIL"
        result.reason = "b_test_not_green"
        result.undeclared = failing_b
        for name in failing_b:
            result.items[name] = CHANGED
        return result

    missing_declared = []
    for name in sorted(added):
        if name not in tests_b or name in tests_a:
            missing_declared.append(name)
    for name in sorted(changed):
        if name not in tests_b or tests_b[name]["file_sha"] == \
                tests_a.get(name, {}).get("file_sha"):
            missing_declared.append(name)
    for name in sorted(removed):
        if name not in tests_a or name in tests_b:
            missing_declared.append(name)
    new_outputs = _new_output(outputs, paths_a, paths_b)
    for path in sorted(outputs - new_outputs):
        if path not in paths_a or path not in paths_b or \
                paths_a[path] == paths_b[path]:
            missing_declared.append(path)
    result.missing_declared = missing_declared

    noisy: List[str] = []
    for name, value in tests_a.items():
        other = tests_r.get(name)
        if other is None or other["result"] != value["result"]:
            noisy.append(name)
    for name in tests_r:
        if name not in tests_a:
            noisy.append(name)
    for path, value in paths_a.items():
        if paths_r.get(path) != value:
            noisy.append(path)
    for path in paths_r:
        if path not in paths_a:
            noisy.append(path)

    changed_keys = set()
    for name, value in tests_a.items():
        if name not in tests_b:
            changed_keys.add(name)
            result.items[name] = MISSING
        elif tests_b[name]["file_sha"] != value["file_sha"]:
            changed_keys.add(name)
            result.items[name] = CHANGED
    for name in tests_b:
        if name not in tests_a:
            changed_keys.add(name)
            result.items[name] = ADDED
    for path, value in paths_a.items():
        if path not in paths_b:
            changed_keys.add(path)
            result.items[path] = MISSING
        elif paths_b[path] != value:
            changed_keys.add(path)
            result.items[path] = CHANGED
    for path in paths_b:
        if path not in paths_a:
            changed_keys.add(path)
            result.items[path] = ADDED
    for key in noisy:
        result.items[key] = NOT_MEASURED_ITEM

    declared_keys = (added | changed | removed | outputs)
    for key in sorted(changed_keys):
        if key in noisy:
            continue
        if key not in declared_keys:
            result.undeclared.append(key)
    result.undeclared = sorted(set(result.undeclared) | {
        key for key in noisy if key in result.waived and key not in declared_keys
        and result.items.get(key) != NOT_MEASURED_ITEM})

    # A waiver only ever covers an item that is not measured: one offered for a
    # dropped, added, changed or failing item is ignored and named, never obeyed.
    for item in sorted(result.waived):
        if item not in result.items:
            result.problems.append("waiver for `%s`, which no item of this run "
                                   "reports" % item)
        elif result.items[item] != NOT_MEASURED_ITEM:
            result.notes.append("waiver for `%s` is ignored: the item is %s, and a "
                                "waiver covers only a not-measured item"
                                % (item, result.items[item]))
            del result.waived[item]
    if result.problems:
        result.reason = "invalid_waiver"
        result.verdict = NO_VERDICT
        return result

    found, untried = _planted_findings(reference, candidate)
    if not found:
        for path in untried:
            result.items.setdefault(path, NOT_MEASURED_ITEM)
        result.planted_checked = False
    else:
        result.planted_checked = True

    # The pinned check's own list against the compare's reading.
    deleted_files = {_test_file(name) for name in tests_a
                     if name not in tests_b
                     and all(other not in tests_b for other in tests_a
                             if _test_file(other) == _test_file(name))}
    changed_files = ({_test_file(name) for name in tests_a
                      if name not in tests_b} |
                     {_test_file(name) for name in tests_a
                      if name in tests_b
                      and tests_b[name]["file_sha"] != tests_a[name]["file_sha"]})         - deleted_files
    if set(pinned.get("changed") or []) != changed_files \
            or set(pinned.get("deleted") or []) != deleted_files:
        result.verdict = "FAIL"
        result.reason = "pinned_disagreement"
        result.notes.append(
            "the pinned check names changed %s and deleted %s; the records show "
            "changed %s and deleted %s"
            % (sorted(pinned.get("changed") or []) or "nothing",
               sorted(pinned.get("deleted") or []) or "nothing",
               sorted(changed_files) or "nothing",
               sorted(deleted_files) or "nothing"))
        return result

    # The verdict, in the row's order.
    if result.missing_declared:
        result.verdict = "FAIL"
        result.reason = "declared_change_missing"
        return result
    if result.undeclared:
        result.verdict = "FAIL"
        result.reason = ("undeclared_drop"
                         if any(result.items.get(name) == MISSING
                                for name in result.undeclared)
                         else "undeclared_change")
        return result
    if not found:
        result.verdict = "NOT_MEASURED"
        result.reason = "planted_not_tried"
        result.notes.append("the planted difference was not shown in: %s"
                            % ", ".join(untried))
        return result
    unwaived = sorted(item for item, value in result.items.items()
                      if value == NOT_MEASURED_ITEM and item not in result.waived)
    if unwaived:
        result.verdict = "NOT_MEASURED"
        result.reason = "noise_floor"
        return result
    if not complete:
        result.verdict = "INCOMPLETE"
        result.reason = "runner_lost"
        result.notes.append("%d attempt(s) lost to the runner; a lost runner is "
                            "INCOMPLETE and repeated, not a failed test" % len(lost))
        return result
    if declared:
        result.verdict = "PASS"
        result.reason = "declared_changes_present"
        return result
    if tests_a == tests_b and paths_a == paths_b:
        result.verdict = "NO OUTPUT CHANGE"
        result.reason = "no_output_change_or_none_declared"
        return result
    result.verdict = "NOT_MEASURED"
    result.reason = "noise_floor"
    return result


# ---------------------------------------------------------------------------
# Writing the record (frozen tables, frozen ledger call)


def _verdict_id(conn, sprint: str) -> str:
    rows = conn.execute("SELECT id FROM ab_verdicts WHERE sprint=?",
                        (sprint,)).fetchall()
    return "AB-%s-%d" % (sprint, len(rows) + 1)


def _attempt_status(attempt: Dict[str, Any]) -> str:
    if attempt["status"] != "complete":
        return "incomplete"
    return "complete" if attempt["conclusion"] == "green" else "failed"


def write(conn, ledger, result: Result, at: str = "") -> Optional[str]:
    """Write one verdict, every attempt, the items and the waivers."""
    data = result.record
    sprint = data.get("sprint")
    if not sprint:
        raise AbRefused("record_invalid", "no sprint")
    if result.verdict is None:
        return None
    if result.verdict not in schema.VERDICTS:
        raise AbRefused("verdict_unknown", str(result.verdict))
    if result.problems:
        raise AbRefused("record_invalid", "; ".join(result.problems[:3]))

    reference, repeat, candidate = (data["reference"], data["repeat"],
                                    data["candidate"])
    attempts = data["attempts"]
    existing = conn.execute(
        "SELECT id, a_run, b_run, a_tree_sha, b_tree_sha FROM ab_verdicts "
        "WHERE sprint=?", (sprint,)).fetchall()
    for row in existing:
        if row["a_run"] == reference["run_id"]:
            raise AbRefused("already_recorded",
                            f"A run `{row['a_run']}` already carries verdict "
                            f"`{row['id']}`")
        if row["b_run"] == candidate["run_id"]:
            raise AbRefused("already_recorded",
                            f"B run `{row['b_run']}` already carries verdict "
                            f"`{row['id']}`")
        if (row["a_tree_sha"], row["b_tree_sha"]) == (reference["tree_sha"],
                                                      candidate["tree_sha"]):
            raise AbRefused("already_recorded",
                            f"the tree pair already carries verdict `{row['id']}`: "
                            f"a re-run on one tree is a flip, not a new verdict")
    verdict_id = _verdict_id(conn, sprint)
    attempt_no = len(existing) + 1
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
            "manifest_hash, started_at, ended_at, status) VALUES(?, 'A', ?, ?, "
            "?, ?, ?, ?, ?)",
            (reference["run_id"], sprint, attempt_no, reference["tree_sha"],
             _manifest_hash(reference), reference.get("started_at"),
             reference.get("ended_at"), "complete"))
        conn.execute(
            "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
            "manifest_hash, started_at, ended_at, status) VALUES(?, 'A', ?, ?, "
            "?, ?, ?, ?, ?)",
            (repeat["run_id"], sprint, attempt_no, repeat["tree_sha"],
             _manifest_hash(repeat), repeat.get("started_at"),
             repeat.get("ended_at"), "complete"))
        for ordinal, attempt in enumerate(attempts, 1):
            run = (candidate if attempt["run_id"] == candidate["run_id"]
                   else {"paths": reference.get("paths", {}),
                         "tests": {"x": {"result": "pass", "file_sha": "0" * 64}}})
            conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, started_at, ended_at, status) VALUES(?, 'B', ?, "
                "?, ?, ?, NULL, NULL, ?)",
                (attempt["run_id"], sprint, ordinal, attempt["tree_sha"],
                 _manifest_hash(run), _attempt_status(attempt)))
        conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "noise_floor, compared_paths, declared_changes, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (verdict_id, sprint, reference["run_id"], repeat["run_id"],
             candidate["run_id"], reference["tree_sha"], candidate["tree_sha"],
             attempt_no, result.verdict, 1 if result.planted_checked else 0,
             "repeat", json.dumps(sorted(set(reference.get("paths", {})) |
                                         set(candidate.get("paths", {})))),
             json.dumps(result.declared), at))
        for index, (path, item) in enumerate(sorted(result.items.items())):
            conn.execute("INSERT INTO ab_items(id, verdict_id, path, result, "
                         "detail) VALUES(?, ?, ?, ?, ?)",
                         ("AI-%s-%d" % (verdict_id, index), verdict_id, path,
                          item, result.reason))
        for index, (item, source) in enumerate(sorted(result.waived.items())):
            conn.execute("INSERT INTO waivers(id, verdict_id, item, "
                         "owner_source_id, text, created_at) VALUES(?, ?, ?, ?, "
                         "?, ?)",
                         ("W-%s-%d" % (verdict_id, index), verdict_id, item,
                          source, "per-item waiver (AB-1)", at))
        event = ifc.Event(
            event_id="EV-%s" % verdict_id, kind="ab", entity_type="ab_verdict",
            entity_id=verdict_id, at=at, actor_role="governor",
            payload={"verdict": result.verdict, "reason": result.reason,
                     "sprint": sprint, "quarantined": result.quarantined,
                     "attempts": [attempt["run_id"] for attempt in attempts]})
        ledger.append(conn, event, 0)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return verdict_id


def _ledger_from(spec) -> Any:
    """The Ledger the caller supplies: P02's, or a module:function of its own."""
    if not spec:
        raise AbRefused("ledger_missing",
                        "the verdict is recorded through the frozen Ledger.append "
                        "call: pass --ledger module:function (P02 lands in "
                        "parallel; nothing here opens a second store)")
    module_name, _, attribute = spec.partition(":")
    try:
        module = __import__(module_name)
        factory = getattr(module, attribute)
        return factory()
    except Exception:  # noqa: BLE001 - any failure is one refusal
        raise AbRefused("ledger_missing", spec) from None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", required=True, help="the sprint record (JSON)")
    parser.add_argument("--brief-out", help="write the sprint brief here")
    parser.add_argument("--control", help="the control.db to record the verdict in")
    parser.add_argument("--ledger", help="module:function returning the Ledger "
                                         "implementation (P02's, when it lands)")
    parser.add_argument("--at", default=None, help="the timestamp the verdict is written at")
    parser.add_argument("--waiver", action="append", default=[],
                        help="item=owner-source-id (repeatable)")
    args = parser.parse_args(argv)

    waivers = {}
    for raw in args.waiver:
        item, _, source = raw.partition("=")
        if not item or not source:
            print("waiver_invalid: expected item=owner-source-id", file=sys.stderr)
            return 2
        waivers[item] = source
    try:
        data = _load_record(args.record)
        result = compare(data, waivers=waivers)
        brief = result.brief()
        if args.brief_out:
            Path(args.brief_out).write_text(brief + "\n", encoding="utf-8")
        print(brief)
        if args.control:
            ledger = _ledger_from(args.ledger)
            conn = schema.open_control(args.control, create=False)
            try:
                contract_suite.require_tables(conn, schema.REQUIRED_TABLES["ab-1"])
                written = write(conn, ledger, result,
                                at=args.at or "1970-01-01T00:00:00")
            finally:
                conn.close()
            print("recorded: %s" % (written or "no verdict, nothing written"))
    except AbRefused as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2
    return 0 if result.verdict in ("PASS", "NO OUTPUT CHANGE") else 1


if __name__ == "__main__":
    sys.exit(main())
