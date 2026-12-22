#!/usr/bin/env python3
"""The sprint A/B compare, in two halves: `collect` and `compare` (AB-1).

**`collect` builds the record from evidence. It judges nothing.** Everything it
can read from the repository it derives from git in the local clone: the base and
head tree SHAs, the frozen head, every commit of the range, the first-parent
merges and the step PR each belongs to (from the host's saved PR JSON), the blob
hash of every test file at the revision the arm ran on, the changed and deleted
test files, the declared derived files (read at the *base* revision), and a
regeneration commit's after-state hashes. From files the caller names it takes
the arms' test results, the arms' and the planted run's output folders (a
sha256 per path), the host's saved run list and check-runs, and the shared-state
restore check. Every input is recorded with its path and sha256. No network.

**`compare` judges, and re-derives every git fact itself.** A record that
disagrees with git gets no verdict. What it still takes on trust is short and
named in its own verdict text:

* the arms' test *results* (the report each run produced; its hash is recorded),
* the host's saved run conclusions and whether a run completed a test step,
* the output files themselves (compare re-hashes every one it is given),
* the shared-state restore check,
* the owner's per-item waivers.

The rules of the step row, unchanged: two directions over results and files; the
noise floor; no verdict on a stale A, an unattributed commit, a lost runner with
no complete attempt, more than three lost attempts, a failed restore, a missing
manifest, or a host run for the frozen head that is not there; a flip is not a
pass; the planted difference is computed from the output files; the pinned
check's own list is reconciled on the test files and the rest is named.

Round 3's additions for an honest sprint: a test skipped in A, in its repeat and
in B is unchanged; a *new* skip needs a declaration; the pinned check's
`docs/baseline/*` entries are named, not a disagreement; a lost runner is
cancelled, timed out or a failure without a completed test step on the host side
too; `write()` lets INCOMPLETE and NOT_MEASURED be followed by a later verdict on
the same trees (all attempts stay stored) but never a FAIL; a stored run row is
reused when it is identical (sprint 1's B run is sprint 2's A) and refused when
it differs; a FAIL is stored per tree pair whatever the sprint's name.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import contract_suite
import interfaces as ifc
import state_schema as schema

NO_VERDICT = None

RUN_STATUSES = ("complete", "incomplete", "failed", "aborted")
ATTEMPT_STATUSES = ("complete", "incomplete")
CONCLUSIONS = ("green", "failed")
#: A test's result, as the run's own report states it.
TEST_RESULTS = ("pass", "fail", "skipped", "error")
PINNED_CONCLUSIONS = ("success", "failure")
#: How a host run ends. A run that did not complete a test step is a *lost*
#: runner whatever the host calls it.
HOST_CONCLUSIONS = ("success", "failure", "cancelled", "timed_out")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
HEX = re.compile(r"^[0-9a-f]{8,64}$")

SAME, CHANGED, MISSING, NOT_MEASURED_ITEM, ADDED = (
    "same", "changed", "missing", "not_measured", "added")

MAX_LOST_ATTEMPTS = 3

#: The test paths the pinned workflow diffs (its own globs).
TEST_GLOBS = ("tests/*", "*/tests/*")
BASELINE_GLOB = "docs/baseline/*"

#: What `compare` does not derive itself, named in its verdict.
TRUSTED = (
    "the arms' test results (each run's own report, hash recorded)",
    "the host's saved run conclusions and whether a run completed a test step",
    "the output files (compare re-hashes every one it is given)",
    "the shared-state restore check",
    "the owner's per-item waivers",
)


class AbRefused(RuntimeError):
    """A record, a write or an input the tool refuses; `code` names why."""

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
    trusted: Tuple[str, ...] = TRUSTED

    def listed_by_name(self) -> List[str]:
        return ["%s (PR #%s, %s)" % (row["name"], row["pr"], row["kind"])
                for row in self.declared]

    def brief(self) -> str:
        data = self.record
        git = data.get("git") or {}
        runs = data.get("runs") or {}
        lines = ["# Sprint %s A/B brief" % (data.get("sprint") or "?"), ""]
        lines += ["| item | value |", "|---|---|",
                  "| base | `%s` (tree `%s`) |" % (git.get("base_sha"),
                                                  git.get("base_tree_sha")),
                  "| tree A ran on | `%s` |" % (runs.get("reference") or {}).get(
                      "tree_sha"),
                  "| `main`'s tree at admission | `%s` |"
                  % (data.get("admission") or {}).get("main_tree_sha"),
                  "| frozen head | `%s` (tree `%s`) |" % (git.get("frozen_head"),
                                                          git.get("head_tree_sha")),
                  "| the counted B run | `%s` |"
                  % (runs.get("candidate") or {}).get("run_id")]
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
            host = attempt.get("host") or {}
            lines.append("- `%s` head `%s` tree `%s`: %s / %s (host: %s, test "
                         "step completed: %s)"
                         % (attempt.get("run_id"), str(attempt.get("head"))[:7],
                            str(attempt.get("tree_sha"))[:7],
                            attempt.get("status"), attempt.get("conclusion"),
                            host.get("conclusion", "?"),
                            host.get("completed_test_step", "?")))
        lines.append("")
        lines.append("## Pinned check and the host's runs (R17)")
        pinned = data.get("pinned_check") or {}
        lines.append("- pinned check (%s):" % pinned.get("source", "?"))
        for path in pinned.get("test_files_changed") or []:
            lines.append("  - test file changed: `%s`" % path)
        for path in pinned.get("test_files_deleted") or []:
            lines.append("  - test file deleted: `%s`" % path)
        for path in pinned.get("baseline_files") or []:
            lines.append("  - outside the test set, named only: `%s`" % path)
        for run in data.get("host", {}).get("runs", []):
            lines.append("- host run `%s` on `%s`: %s (test step completed: %s)"
                         % (run.get("run_id"), str(run.get("sha"))[:7],
                            run.get("conclusion"), run.get("completed_test_step")))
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
                lines.append("- `%s`: waived by the owner, source `%s`" % (item, source))
        history = data.get("history") or {}
        if history.get("last_runs_ended_well") is False:
            lines += ["", "## Named before the sprint",
                      "- the project's last runs did not end well: %s"
                      % history.get("detail", "no detail recorded")]
        for problem in self.problems:
            lines.append("- record problem: %s" % problem)
        for note in self.notes:
            lines.append("- %s" % note)
        lines += ["", "## What this verdict takes on trust"]
        lines += ["- %s" % item for item in self.trusted]
        lines += ["", "## Verdict", "",
                  "%s%s" % (self.verdict or "NO VERDICT",
                            " (%s)" % self.reason if self.reason else "")]
        if self.quarantined:
            lines.append("The gate is quarantined: a flip on one tree is not a "
                         "pass (CTL-5).")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# git, read-only, in a local clone


def _git(repo: str, *args: str, timeout: int = 120) -> str:
    try:
        run = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                             text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AbRefused("git_failed", f"{type(exc).__name__}") from None
    if run.returncode != 0:
        raise AbRefused("git_failed",
                        "git %s: %s" % (" ".join(args), run.stderr.strip()[:200]))
    return run.stdout


def _rev(repo: str, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", "%s^{commit}" % ref).strip()


def _tree(repo: str, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", "%s^{tree}" % ref).strip()


def _blob(repo: str, rev: str, path: str) -> Optional[str]:
    """The git blob id of `path` at `rev`, or None when it is not there."""
    try:
        return _git(repo, "rev-parse", "--verify", "%s:%s" % (rev, path)).strip()
    except AbRefused:
        return None


def _file_list(repo: str, spec: Sequence[str]) -> List[str]:
    out = _git(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", *spec)
    return [line for line in out.splitlines() if line]


def _name_status(repo: str, base: str, head: str, paths: Sequence[str]) -> Dict[str, str]:
    out = _git(repo, "diff", "--no-renames", "--name-status", "%s...%s" % (base, head),
               "--", *paths)
    result = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            result[parts[-1].strip()] = parts[0].strip()
    return result


def _commits(repo: str, base: str, head: str) -> List[str]:
    return [line.strip() for line in
            _git(repo, "rev-list", "%s..%s" % (base, head)).splitlines() if line.strip()]


def _first_parent_merges(repo: str, base: str, head: str) -> List[Dict[str, Any]]:
    """The merges on the first-parent path, oldest first, with their commits."""
    merges = []
    for line in _git(repo, "rev-list", "--first-parent", "--merges",
                     "%s..%s" % (base, head)).splitlines():
        sha = line.strip()
        if not sha:
            continue
        parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        if len(parents) < 2:
            continue
        merges.append({"merge_sha": sha, "first_parent": parents[0],
                       "head_sha": parents[1]})
    # oldest first: the merge nearest the base has the most commits after it
    merges.sort(key=lambda item: len(_commits(repo, item["merge_sha"], head)),
                reverse=True)
    for merge in merges:
        merge["commits"] = _introduced(repo, merge["merge_sha"],
                                       merge["first_parent"])
    return merges


def _introduced(repo: str, merge_sha: str, first_parent: str) -> List[str]:
    return _commits(repo, first_parent, merge_sha)


def _sha256_file(path) -> Optional[str]:
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()


def _hash_dir(root) -> Dict[str, str]:
    out = {}
    base = Path(root)
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_file():
            out[path.relative_to(base).as_posix()] = _sha256_file(path) or ""
    return out


def _load_json(path, what) -> Any:
    file = Path(path)
    if not file.is_file():
        raise AbRefused(f"{what}_missing", str(file))
    try:
        return json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AbRefused(f"{what}_unreadable",
                        f"{path}: {type(exc).__name__}") from None


def _declared_derived(repo: str, base: str, spec) -> Dict[str, str]:
    """The declared derived files, read at the base revision (never the head)."""
    if not spec:
        return {}
    data = _load_json(spec, "derived")
    if isinstance(data, dict) and "paths" in data:
        data = data["paths"]
    if not isinstance(data, dict):
        raise AbRefused("derived_invalid", "not a {path: sha256} object")
    out = {}
    for path, value in data.items():
        recorded = _blob(repo, base, path)
        if not HEX.match(str(value or "")):
            raise AbRefused("derived_invalid", f"{path}: not a hash")
        out[path] = str(value)
        if recorded is None:
            raise AbRefused("derived_invalid",
                            f"{path}: declared derived but not at the base revision")
    return out


# ---------------------------------------------------------------------------
# collect


#: What sprint 1 has no producer for, who will produce it, and when.
NO_PRODUCER = {
    "runs.reference.tests": ("the per-test results of the reference run",
                             "S10's run wrapper (MRG-2 manifest) writes the "
                             "results file", "when S10 lands"),
    "runs.candidate.tests": ("the per-test results of the B run",
                             "S10's run wrapper", "when S10 lands"),
    "planted.outputs": ("a copy of A with one planted difference and its output "
                        "folder", "S10's A/B SOP gate", "when S10 lands"),
    "shared_state.restore": ("the restore check of shared state",
                             "S10's A/B SOP gate", "when S10 lands"),
}


def collect(spec_source, git_only: bool = False) -> Dict[str, Any]:
    """Build the record from git and the files the caller names.

    `git_only` builds the git half and records what is missing with its
    producer: a fact sprint 1 has no producer for is named, never required
    silently.
    """
    spec = _load_record(spec_source, "spec")
    repo = spec.get("repo")
    if not isinstance(repo, dict) or not repo.get("path"):
        raise AbRefused("spec_invalid", "repo.path is missing")
    path, base, head = repo["path"], repo.get("base_ref"), repo.get("head_ref")
    if not (isinstance(base, str) and base and isinstance(head, str) and head):
        raise AbRefused("spec_invalid", "repo.base_ref and repo.head_ref are required")
    base_sha, head_sha = _rev(path, base), _rev(path, head)
    base_tree, head_tree = _tree(path, base_sha), _tree(path, head_sha)

    inputs: Dict[str, Dict[str, str]] = {}

    def named(label: str, file) -> Any:
        data = _load_json(file, label.replace(".", "_"))
        inputs[label] = {"path": str(file), "sha256": _sha256_file(file) or ""}
        return data

    runs_spec = spec.get("runs") or {}
    runs: Dict[str, Any] = {}
    for arm in (() if git_only else ("reference", "repeat", "candidate")):
        arm_spec = runs_spec.get(arm) or {}
        results = named("runs.%s.tests" % arm, arm_spec.get("tests")) \
            if arm_spec.get("tests") else {}
        if not isinstance(results, dict) or not results:
            raise AbRefused("spec_invalid", f"runs.{arm}.tests names no results")
        rev = base_sha if arm in ("reference", "repeat") else head_sha
        tests = {}
        for name, value in results.items():
            if not isinstance(value, dict):
                raise AbRefused("spec_invalid", f"{arm}: {name} is not an object")
            file = name.split("::", 1)[0]
            blob = _blob(path, rev, file)
            if blob is None:
                raise AbRefused("test_file_missing",
                                f"{arm}: {file} is not at {rev[:7]}")
            tests[name] = {"result": value.get("result"), "file_sha": blob}
        outputs = arm_spec.get("outputs")
        if outputs:
            runs_out = _hash_dir(outputs)
            if not runs_out:
                raise AbRefused("outputs_empty", f"{arm}: {outputs}")
            inputs["runs.%s.outputs" % arm] = {"path": str(outputs),
                                               "sha256": _hash_dir_digest(runs_out)}
        else:
            runs_out = {}
        runs[arm] = {"run_id": arm_spec.get("run_id") or arm, "tree_sha":
                     base_tree if arm in ("reference", "repeat") else head_tree,
                     "status": "complete", "tests": tests, "outputs": runs_out}
        if arm == "candidate":
            runs[arm]["frozen_head"] = head_sha

    planted_spec = spec.get("planted") or {}
    planted: Dict[str, Any] = {}
    if planted_spec:
        planted_dir = planted_spec.get("outputs")
        observed_dir = planted_spec.get("observed") or planted_dir
        planted_hashes = _hash_dir(planted_dir)
        if not planted_hashes:
            raise AbRefused("outputs_empty", f"planted: {planted_dir}")
        inputs["planted.outputs"] = {"path": str(planted_dir),
                                     "sha256": _hash_dir_digest(planted_hashes)}
        if observed_dir != planted_dir:
            inputs["planted.observed"] = {"path": str(observed_dir),
                                          "sha256": _hash_dir_digest(
                                              _hash_dir(observed_dir))}
        for rel, value in planted_hashes.items():
            planted[rel] = {
                "base": {"file": str(Path(planted_spec.get("base") or planted_dir)
                                     / rel),
                         "sha256": runs["reference"]["outputs"].get(rel)},
                "planted": {"file": str(Path(planted_dir) / rel), "sha256": value},
                "observed": {"file": str(Path(observed_dir) / rel),
                             "sha256": (_hash_dir(observed_dir) or {}).get(rel)},
            }

    commits = _commits(path, base_sha, head_sha)
    if not commits:
        raise AbRefused("empty_range", f"{base[:7]}..{head[:7]} holds no commit")
    host_spec = spec.get("host") or {}
    prs_json = named("host.pull_requests", host_spec["pull_requests"]) \
        if host_spec.get("pull_requests") else []
    pr_by_merge = {}
    for pr in prs_json if isinstance(prs_json, list) else []:
        if isinstance(pr, dict) and pr.get("merge_commit_sha"):
            pr_by_merge[pr["merge_commit_sha"]] = pr
    merges = _first_parent_merges(path, base_sha, head_sha)
    attributed: Dict[str, Dict[str, Any]] = {}
    prs = []
    for merge in merges:
        pr = pr_by_merge.get(merge["merge_sha"], {})
        number = pr.get("number")
        prs.append({"number": number, "merge_sha": merge["merge_sha"],
                    "head_sha": merge["head_sha"],
                    "declared_test_files": sorted(
                        (path_ for path_ in (pr.get("files") or [])),
                        key=lambda item: item),
                    "declared": _declared_from(pr)})
        for commit in _introduced(path, merge["merge_sha"], merge["first_parent"]):
            attributed[commit] = {"pr": number, "merge_sha": merge["merge_sha"]}
    for commit in commits:
        if commit not in attributed:
            # a direct commit on the range that no merge brought in
            attributed[commit] = {"pr": None, "merge_sha": None}

    derived = _declared_derived(path, base_sha, spec.get("derived"))
    regenerations = []
    for commit in commits:
        parents = _git(path, "rev-list", "--parents", "-n", "1", commit).split()[1:]
        if len(parents) != 1:
            continue
        changed = _name_status(path, parents[0], commit, ["."])
        if not changed or not set(changed) <= set(derived):
            continue
        after = {rel: _blob(path, commit, rel) for rel in changed}
        regenerations.append({"sha": commit, "parent_sha": parents[0],
                              "paths": {rel: value for rel, value in after.items()
                                        if value}})

    pinned = _name_status(path, base_sha, head_sha,
                          list(TEST_GLOBS) + [BASELINE_GLOB])
    test_changed = sorted(p for p, s in pinned.items()
                          if s in ("M", "A") and not p.startswith("docs/"))
    test_deleted = sorted(p for p, s in pinned.items()
                          if s == "D" and not p.startswith("docs/"))
    baseline_files = sorted(p for p, s in pinned.items()
                            if s in ("M", "A", "D") and p.startswith("docs/"))

    host_runs = []
    if host_spec.get("runs"):
        data = named("host.runs", host_spec["runs"])
        for run in data if isinstance(data, list) else []:
            if not isinstance(run, dict) or not SHA40.match(str(run.get("sha") or "")):
                raise AbRefused("host_invalid", "a host run has no commit sha")
            host_runs.append({"run_id": str(run.get("run_id")),
                              "sha": run["sha"],
                              "conclusion": run.get("conclusion"),
                              "completed_test_step": bool(
                                  run.get("completed_test_step", True))})
    if host_spec.get("check_runs"):
        named("host.check_runs", host_spec["check_runs"])

    attempts = []
    for attempt in spec.get("attempts") or []:
        if not isinstance(attempt, dict) or not attempt.get("run_id"):
            raise AbRefused("spec_invalid", "an attempt has no run_id")
        attempts.append(dict(attempt))
    if not attempts and not git_only:
        attempts = [{"run_id": runs["candidate"]["run_id"], "head": head_sha,
                     "tree_sha": head_tree, "status": "complete",
                     "conclusion": "green"}]

    admission = spec.get("admission") or {}
    main_tree = admission.get("main_tree_sha")
    if not main_tree and admission.get("main_ref"):
        main_tree = _tree(path, _rev(path, admission["main_ref"]))
    if not main_tree:
        raise AbRefused("spec_invalid", "admission names neither main_tree_sha "
                                        "nor main_ref")

    restore = spec.get("shared_state") or {}
    if restore:
        named("shared_state.restore", restore.get("file")) if restore.get("file") \
            else None
        restore_ok = bool(restore.get("ok"))
        restore_detail = restore.get("detail")
    else:
        restore_ok, restore_detail = False, "the spec names no restore check"

    record = {
        "schema_version": 2,
        "sprint": spec.get("sprint"),
        "provenance": {"repo": {"path": str(path), "base_ref": base,
                                "head_ref": head, "base_sha": base_sha,
                                "head_sha": head_sha},
                       "inputs": inputs,
                       "collected_at": spec.get("at")},
        "git": {"base_sha": base_sha, "base_tree_sha": base_tree,
                "frozen_head": head_sha, "head_tree_sha": head_tree,
                "commits": commits,
                "first_parent_merges": merges,
                "changed_test_files": test_changed,
                "deleted_test_files": test_deleted,
                "derived": derived,
                "regenerations": regenerations},
        "admission": {"main_tree_sha": main_tree,
                      "main_ref": admission.get("main_ref")},
        "runs": runs,
        "planted": planted,
        "attempts": attempts,
        "prs": prs,
        "host": {"runs": host_runs,
                 "check_runs": inputs.get("host.check_runs")},
        "pinned_check": {"source": "git diff (the pinned workflow's own command)",
                         "test_files_changed": [p for p in test_changed
                                                if p in pinned],
                         "test_files_deleted": [p for p in test_deleted
                                                if p in pinned],
                         "baseline_files": baseline_files},
        "shared_state": {"restore": {"ok": restore_ok, "detail": restore_detail}},
        "history": spec.get("history") or {},
        "trusted": list(TRUSTED),
    }
    if spec.get("waivers"):
        record["waivers"] = named("waivers", spec["waivers"])
    if git_only:
        record["missing"] = [{"field": field, "what": NO_PRODUCER[field][0],
                              "producer": NO_PRODUCER[field][1],
                              "when": NO_PRODUCER[field][2]}
                             for field in ("runs.reference.tests",
                                           "runs.candidate.tests",
                                           "planted.outputs",
                                           "shared_state.restore")]
        record["git_only"] = True
    return record


def _hash_dir_digest(hashes: Dict[str, str]) -> str:
    payload = json.dumps(hashes, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _declared_from(pr: Dict[str, Any]) -> Dict[str, List[str]]:
    declared = pr.get("declared") if isinstance(pr.get("declared"), dict) else {}
    out = {"tests_added": [], "tests_changed": [], "tests_removed": [],
           "outputs": []}
    for key in out:
        value = declared.get(key) or []
        if isinstance(value, list):
            out[key] = [str(item) for item in value if str(item).strip()]
    files = [str(item) for item in (pr.get("files") or [])]
    out["test_files"] = [name for name in files
                         if "/tests/" in name or name.startswith("tests/")]
    return out


# ---------------------------------------------------------------------------
# validate, then judge


def _load_record(source, what="record") -> Dict[str, Any]:
    if isinstance(source, dict):
        return source
    path = Path(source)
    if not path.is_file():
        raise AbRefused(f"{what}_missing", str(path))
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AbRefused(f"{what}_unreadable", f"{path}: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise AbRefused(f"{what}_unreadable", f"{path}: not an object")
    return data


def _sha(value) -> bool:
    return isinstance(value, str) and bool(SHA40.match(value))


def _nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _problems_run(name: str, run, allow_missing_result: bool,
                  outputs_checked: bool) -> List[str]:
    out = []
    if not isinstance(run, dict):
        return [f"{name} is not an object"]
    for key in ("run_id", "tree_sha", "status", "tests"):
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
                pass                    # a missing result in B is a finding
            elif result not in TEST_RESULTS:
                out.append(f"{name}.tests[{test}].result {result!r} is not one of "
                           f"{TEST_RESULTS}")
            if not HEX.match(str(value.get("file_sha") or "")):
                out.append(f"{name}.tests[{test}].file_sha is absent or not a hash")
    outputs = run.get("outputs")
    if outputs is not None:
        if not isinstance(outputs, dict) or not outputs:
            out.append(f"{name}.outputs is empty or not an object")
        else:
            for rel, value in outputs.items():
                if not HEX.match(str(value or "")):
                    out.append(f"{name}.outputs[{rel}] is not a hash")
    elif not outputs_checked:
        out.append(f"{name}.outputs is missing: the manifest is not reportable")
    return out


def validate(record) -> List[str]:
    problems: List[str] = []
    if not _nonempty(record.get("sprint")):
        problems.append("sprint is empty")
    if record.get("schema_version") != 2:
        problems.append("schema_version is not 2: this is not a collected record")
    git = record.get("git")
    if not isinstance(git, dict):
        problems.append("git is missing: the facts a verdict rests on are not "
                        "derived")
        return problems
    for key in ("base_sha", "base_tree_sha", "frozen_head", "head_tree_sha"):
        if not _sha(git.get(key)):
            problems.append(f"git.{key} is absent or not a commit sha")
    commits = git.get("commits")
    if not isinstance(commits, list) or not commits:
        problems.append("git.commits is empty")
    elif any(not _sha(commit) for commit in commits):
        problems.append("git.commits holds something that is not a sha")
    elif git.get("frozen_head") not in commits:
        problems.append("git.commits does not hold the frozen head")
    derived = git.get("derived")
    if derived is not None and (not isinstance(derived, dict) or not all(
            HEX.match(str(value or "")) for value in derived.values())):
        problems.append("git.derived is not a {path: hash} object")
    for index, regen in enumerate(git.get("regenerations") or []):
        if not isinstance(regen, dict):
            problems.append(f"git.regenerations[{index}] is not an object")
            continue
        if not _sha(regen.get("sha")) or not _sha(regen.get("parent_sha")):
            problems.append(f"git.regenerations[{index}] names no sha or parent_sha")
        paths = regen.get("paths")
        if isinstance(paths, list):
            problems.append(f"git.regenerations[{index}].paths is a list, not a "
                            f"{{path: hash}} object")
        elif not isinstance(paths, dict) or not paths:
            problems.append(f"git.regenerations[{index}].paths is empty or not an "
                            f"object")
        elif not all(HEX.match(str(value or "")) for value in paths.values()):
            problems.append(f"git.regenerations[{index}].paths holds a value that "
                            f"is not a hash")

    admission = record.get("admission")
    if not isinstance(admission, dict) or not _sha(admission.get("main_tree_sha")):
        problems.append("admission.main_tree_sha is absent: a stale A can not be "
                        "told from a valid one")

    runs = record.get("runs")
    if not isinstance(runs, dict):
        problems.append("runs is missing")
        return problems
    reference, repeat, candidate = (runs.get("reference"), runs.get("repeat"),
                                    runs.get("candidate"))
    problems += _problems_run("runs.reference", reference, False, True)
    if repeat is None:
        problems.append("runs.repeat is missing: the noise floor is required")
    else:
        problems += _problems_run("runs.repeat", repeat, False, True)
    problems += _problems_run("runs.candidate", candidate, True, True)
    if problems:
        return problems

    # git's own facts against the record
    if reference["tree_sha"] != git["base_tree_sha"]:
        problems.append("runs.reference.tree_sha is not the base tree git holds")
    if repeat["tree_sha"] != git["base_tree_sha"]:
        problems.append("runs.repeat.tree_sha is not the base tree git holds")
    if candidate["tree_sha"] != git["head_tree_sha"]:
        problems.append("runs.candidate.tree_sha is not the head tree git holds")
    if candidate.get("frozen_head") != git["frozen_head"]:
        problems.append("runs.candidate.frozen_head is not git's head commit")
    for arm in ("reference", "repeat", "candidate"):
        for test, value in runs[arm]["tests"].items():
            file = value.get("file_sha")
            if file is None:
                continue
            if not HEX.match(str(file)):
                continue                    # already reported
    bad = sorted(name for name, value in reference["tests"].items()
                 if value.get("result") != "pass"
                 and value.get("result") != "skipped")
    if bad:
        problems.append(f"reference is not a clean baseline: {bad[:3]}")
    if repeat["run_id"] == reference["run_id"]:
        problems.append("runs.repeat.run_id is the reference's own run id")
    if reference["tree_sha"] != admission["main_tree_sha"]:
        problems.append("stale_a: A ran on another tree than main's at admission")

    attempts = record.get("attempts")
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
        if not _sha(attempt.get("tree_sha")):
            problems.append(f"attempts[{index}].tree_sha is not a commit sha")
        if attempt.get("head") == git["frozen_head"] and \
                attempt.get("tree_sha") != git["head_tree_sha"]:
            problems.append(
                f"attempts[{index}] is on the frozen head with another tree: a "
                f"contradiction, not an attempt to ignore")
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

    host = record.get("host")
    if not isinstance(host, dict) or not isinstance(host.get("runs"), list) or \
            not host["runs"]:
        problems.append("host.runs is empty: the host's own run list is evidence")
        host = {"runs": []}
    for index, run in enumerate(host["runs"]):
        if not isinstance(run, dict) or not _sha(run.get("sha")):
            problems.append(f"host.runs[{index}] has no sha")
            continue
        if run.get("conclusion") not in HOST_CONCLUSIONS:
            problems.append(f"host.runs[{index}].conclusion "
                            f"{run.get('conclusion')!r} is not one of "
                            f"{HOST_CONCLUSIONS}")
    if not any(run.get("sha") == git["frozen_head"] for run in host["runs"]
               if isinstance(run, dict)):
        problems.append("no host run for the frozen head")

    pinned = record.get("pinned_check")
    if not isinstance(pinned, dict) or not pinned:
        problems.append("pinned_check is absent or empty")
    else:
        for key in ("test_files_changed", "test_files_deleted"):
            if not isinstance(pinned.get(key), list):
                problems.append(f"pinned_check.{key} is missing")

    restore = ((record.get("shared_state") or {}).get("restore") or {})
    if restore.get("ok") is not True:
        problems.append("restore_failed: the shared state was not restored before "
                        "B (%s)" % (restore.get("detail") or "no check recorded"))

    prs = record.get("prs")
    if not isinstance(prs, list) or not prs:
        problems.append("prs is empty: nothing declares a change and no commit "
                        "can be attributed")
    else:
        for index, pr in enumerate(prs):
            if not isinstance(pr, dict) or not _sha(pr.get("merge_sha")):
                problems.append(f"prs[{index}] names no merge sha")
                continue
            declared = pr.get("declared")
            if not isinstance(declared, dict):
                problems.append(f"prs[{index}].declared is not an object")
                continue
            for key in ("tests_added", "tests_changed", "tests_removed", "outputs"):
                value = declared.get(key, [])
                if not isinstance(value, list):
                    problems.append(f"prs[{index}].declared.{key} is not a list")
    history = record.get("history")
    if history is not None:
        if not isinstance(history, dict) or not isinstance(
                history.get("last_runs_ended_well"), bool):
            problems.append("history.last_runs_ended_well is not a boolean: an "
                            "unknown history is not a good one")
    return problems


def preflight(record) -> List[Dict[str, str]]:
    notes = []
    history = record.get("history") or {}
    if isinstance(history, dict) and history.get("last_runs_ended_well") is False:
        notes.append({"code": "last_runs_not_good",
                      "detail": history.get("detail",
                                            "the project's last runs did not end "
                                            "well")})
    return notes


def _test_file(key: str) -> str:
    return key.split("::", 1)[0]


def _declarations(record) -> List[Dict[str, Any]]:
    out = []
    for pr in record.get("prs") or []:
        declared = pr.get("declared") or {}
        for kind in ("tests_added", "tests_changed", "tests_removed", "outputs"):
            for name in declared.get(kind) or []:
                out.append({"pr": pr.get("number"), "kind": kind, "name": name})
        for name in declared.get("test_files") or []:
            out.append({"pr": pr.get("number"), "kind": "test_files",
                        "name": name})
    return out


def _attribution(record) -> Dict[str, str]:
    out: Dict[str, str] = {}
    git = record.get("git") or {}
    for merge in git.get("first_parent_merges") or []:
        if not isinstance(merge, dict):
            continue
        out[merge.get("merge_sha")] = "merge"
        for commit in merge.get("commits") or []:
            out[commit] = "pr"
    for pr in record.get("prs") or []:
        if isinstance(pr, dict) and pr.get("merge_sha"):
            out[pr["merge_sha"]] = "pr:%s" % pr.get("number")
    derived = git.get("derived") or {}
    for regen in git.get("regenerations") or []:
        if not isinstance(regen, dict):
            continue
        paths = regen.get("paths")
        if not isinstance(paths, dict) or not paths:
            continue
        if set(paths) <= set(derived) and all(
                derived[rel] == value for rel, value in paths.items()):
            out[regen["sha"]] = "regeneration"
    return out


def _output_problems(record) -> List[str]:
    """Every output file a planted triple or a run names is re-hashed here."""
    out = []
    planted = record.get("planted") or {}
    for rel, triple in planted.items():
        if not isinstance(triple, dict):
            out.append(f"planted[{rel}] is not an object")
            continue
        for side in ("base", "planted", "observed"):
            part = triple.get(side)
            if not isinstance(part, dict) or not part.get("file"):
                out.append(f"planted[{rel}].{side} names no file")
                continue
            actual = _sha256_file(part["file"])
            if actual is None:
                out.append(f"planted[{rel}].{side}: {part['file']} can not be read")
            elif actual != part.get("sha256"):
                out.append(f"planted[{rel}].{side}: the file's sha256 is {actual}, "
                           f"the record says {part.get('sha256')}")
    return out


def _planted_findings(record) -> Tuple[bool, List[str]]:
    planted = record.get("planted") or {}
    runs = record.get("runs") or {}
    manifest = set((runs.get("reference") or {}).get("outputs") or {}) | set(
        (runs.get("candidate") or {}).get("outputs") or {})
    if not planted:
        return False, sorted(manifest) or ["(no path)"]
    untried = []
    for rel in sorted(set(planted) | manifest):
        triple = planted.get(rel)
        if not isinstance(triple, dict):
            untried.append(rel)
            continue
        base = (triple.get("base") or {}).get("sha256")
        planted_hash = (triple.get("planted") or {}).get("sha256")
        observed = (triple.get("observed") or {}).get("sha256")
        reference_hash = ((runs.get("reference") or {}).get("outputs") or {}).get(rel)
        if reference_hash is not None and base != reference_hash:
            untried.append(rel)
        elif not (base and planted_hash and observed):
            untried.append(rel)
        elif planted_hash == base:
            untried.append(rel)
        elif observed != planted_hash:
            untried.append(rel)
    return (not untried), untried


def compare(record, waivers: Optional[Dict[str, str]] = None) -> Result:
    """One verdict, or none; `waivers` maps an item to its owner source id."""
    record = _load_record(record)
    result = Result(record=record, verdict=NO_VERDICT)
    result.notes.extend(note["detail"] for note in preflight(record))
    result.waived = dict(waivers or record.get("waivers") or {})
    if not all(_nonempty(source) for source in result.waived.values()):
        result.problems.append("a waiver carries no owner source id")
        result.reason = "invalid_waiver"
        return result

    if record.get("git_only"):
        result.problems = ["%s: %s (%s)" % (item["field"], item["producer"],
                                            item["when"])
                           for item in record.get("missing") or []]
        result.reason = "field_missing"
        result.notes.append("this record is the git half only: a verdict needs "
                            "the fields named above, and each names its producer")
        return result
    problems = validate(record) + _output_problems(record)
    if problems:
        result.problems = problems
        result.reason = ("stale_a" if any(p.startswith("stale_a") for p in problems)
                         else "restore_failed" if any(
                             p.startswith("restore_failed") for p in problems)
                         else "record_invalid")
        return result

    git = record["git"]
    runs = record["runs"]
    reference, repeat, candidate = (runs["reference"], runs["repeat"],
                                    runs["candidate"])
    attempts = record["attempts"]

    # The diff leg and the commit list: re-derived here, not taken as given.
    repo = (record.get("provenance") or {}).get("repo") or {}
    try:
        derived_commits = _commits(repo["path"], git["base_sha"],
                                   git["frozen_head"])
    except AbRefused as exc:
        result.problems.append(f"{exc.code}: {exc.detail}")
        result.reason = "diff_unreadable"
        return result
    if set(derived_commits) != set(git["commits"]) or             len(derived_commits) != len(git["commits"]):
        result.problems.append(
            "git.commits differs from the range git holds (%d recorded, %d in "
            "the repository): a commit is omitted or invented"
            % (len(git["commits"]), len(derived_commits)))
        result.reason = "record_disagrees_with_git"
        return result
    try:
        result.diff = _name_status(repo["path"], git["base_sha"],
                                   git["frozen_head"], ["."])
    except AbRefused as exc:
        result.problems.append(f"{exc.code}: {exc.detail}")
        result.reason = "diff_unreadable"
        return result
    diff_changed = {path for path, status in result.diff.items() if status in ("M", "A")}
    record_changed = set(git.get("changed_test_files") or [])
    if not record_changed <= diff_changed:
        result.problems.append("git.changed_test_files holds a file the diff does "
                               "not change")
        result.reason = "record_disagrees_with_git"
        return result

    attribution = _attribution(record)
    for sha in git["commits"]:
        if sha not in attribution:
            result.problems.append("unattributed_commit: %s" % sha)
            result.reason = "unattributed_commit"
            return result

    host_runs = {run.get("run_id"): run for run in record["host"]["runs"]
                 if isinstance(run, dict)}
    by_sha = {}
    for run in record["host"]["runs"]:
        if isinstance(run, dict):
            by_sha.setdefault(run.get("sha"), []).append(run)

    def host_of(attempt) -> Optional[Dict[str, Any]]:
        run = host_runs.get(attempt.get("host_run"))
        if run is not None:
            return run
        candidates = by_sha.get(attempt.get("head")) or []
        return candidates[0] if candidates else None

    starred = [attempt for attempt in attempts
               if attempt["head"] == git["frozen_head"]]
    complete = [a for a in starred if a["status"] == "complete"]
    lost = []
    for attempt in starred:
        if attempt["status"] != "complete":
            lost.append(attempt)
            continue
        host = host_of(attempt) or {}
        if attempt["conclusion"] == "failed" and not host.get("completed_test_step",
                                                              True):
            lost.append(attempt)          # cancelled, timed out, or a runner failure
    result.attempts = attempts
    if len(lost) > MAX_LOST_ATTEMPTS:
        result.problems.append("%d lost attempts, the plan allows %d"
                               % (len(lost), MAX_LOST_ATTEMPTS))
        result.reason = "attempts_exhausted"
        return result
    counted = next((a for a in complete if a not in lost), None)
    conclusions = {a["conclusion"] for a in complete if a not in lost}
    if len(conclusions) > 1:
        result.verdict = "FAIL"
        result.reason = "same_tree_flip"
        result.quarantined = True
        result.notes.append("attempts on one tree disagree (%s): a same-tree flip "
                            "is not a pass" % ", ".join(
                                "%s/%s" % (a["run_id"], a["conclusion"])
                                for a in complete if a not in lost))
        return result
    if conclusions == {"failed"}:
        result.verdict = "FAIL"
        result.reason = "b_failed"
        return result

    # R17: the host's runs and the pinned check.
    for attempt in starred:
        host = host_of(attempt)
        if host is None:
            continue
        if host.get("conclusion") == "success":
            continue
        if attempt in lost:
            result.notes.append("host run `%s` ended %s and completed no test "
                                "step: a lost runner, repeated"
                                % (host.get("run_id"), host.get("conclusion")))
            continue
        result.verdict = "FAIL"
        result.reason = "pinned_disagreement"
        result.notes.append("host run `%s` for a counted attempt ended %s"
                            % (host.get("run_id"), host.get("conclusion")))
        return result
    pinned = record["pinned_check"]
    computed_test_changed = set(git.get("changed_test_files") or [])
    computed_test_deleted = set(git.get("deleted_test_files") or [])
    pinned_test = {path for path in pinned.get("test_files_changed") or []
                   if path in computed_test_changed or path in computed_test_deleted}
    pinned_deleted = {path for path in pinned.get("test_files_deleted") or []
                      if path in computed_test_deleted}
    if pinned_test != computed_test_changed or pinned_deleted != computed_test_deleted:
        result.verdict = "FAIL"
        result.reason = "pinned_disagreement"
        result.notes.append(
            "the pinned check names changed %s and deleted %s among the test "
            "files; the diff shows changed %s and deleted %s"
            % (sorted(pinned_test) or "nothing", sorted(pinned_deleted) or "nothing",
               sorted(computed_test_changed) or "nothing",
               sorted(computed_test_deleted) or "nothing"))
        return result
    for path in pinned.get("baseline_files") or []:
        result.notes.append("the pinned check also lists `%s`: outside the test "
                            "files, named only" % path)

    # Tests and outputs, both directions, results included.
    declared = _declarations(record)
    result.declared = declared
    added = {row["name"] for row in declared if row["kind"] == "tests_added"}
    changed = {row["name"] for row in declared if row["kind"] == "tests_changed"}
    removed = {row["name"] for row in declared if row["kind"] == "tests_removed"}
    outputs = {row["name"] for row in declared if row["kind"] == "outputs"}
    declared_files = {row["name"] for row in declared if row["kind"] == "test_files"}

    tests_a, tests_b = reference["tests"], candidate["tests"]
    tests_r = repeat["tests"]
    outputs_a = reference.get("outputs") or {}
    outputs_b = candidate.get("outputs") or {}
    outputs_r = repeat.get("outputs") or {}

    failing_b = sorted(name for name, value in tests_b.items()
                       if value.get("result") != "pass"
                       and value.get("result") != "skipped")
    new_skips = sorted(name for name, value in tests_b.items()
                       if value.get("result") == "skipped"
                       and tests_a.get(name, {}).get("result") != "skipped")
    if failing_b:
        result.verdict = "FAIL"
        result.reason = "b_test_not_green"
        result.undeclared = failing_b
        for name in failing_b:
            result.items[name] = CHANGED
        return result
    for name in new_skips:
        if name not in declared_files and _test_file(name) not in declared_files \
                and name not in added and name not in changed:
            result.undeclared.append(name)
            result.items[name] = CHANGED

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
    new_outputs = {rel for rel in outputs if rel in outputs_b and rel not in outputs_a}
    for rel in sorted(outputs - new_outputs):
        if rel not in outputs_a or rel not in outputs_b or \
                outputs_a[rel] == outputs_b[rel]:
            missing_declared.append(rel)
    result.missing_declared = missing_declared

    noisy: List[str] = []
    for name, value in tests_a.items():
        other = tests_r.get(name)
        if other is None or other["result"] != value["result"]:
            noisy.append(name)
    for name in tests_r:
        if name not in tests_a:
            noisy.append(name)
    for rel, value in outputs_a.items():
        if outputs_r.get(rel) != value:
            noisy.append(rel)
    for rel in outputs_r:
        if rel not in outputs_a:
            noisy.append(rel)

    changed_keys = set()
    for name, value in tests_a.items():
        if name not in tests_b:
            changed_keys.add(name)
            result.items[name] = MISSING
        elif tests_b[name]["file_sha"] != value["file_sha"]:
            changed_keys.add(name)
            result.items[name] = CHANGED
        elif tests_b[name].get("result") != value.get("result"):
            changed_keys.add(name)
            result.items[name] = CHANGED
    for name in tests_b:
        if name not in tests_a:
            changed_keys.add(name)
            result.items[name] = ADDED
    for rel, value in outputs_a.items():
        if rel not in outputs_b:
            changed_keys.add(rel)
            result.items[rel] = MISSING
        elif outputs_b[rel] != value:
            changed_keys.add(rel)
            result.items[rel] = CHANGED
    for rel in outputs_b:
        if rel not in outputs_a:
            changed_keys.add(rel)
            result.items[rel] = ADDED
    for key in noisy:
        result.items[key] = NOT_MEASURED_ITEM

    declared_keys = added | changed | removed | outputs
    for key in sorted(changed_keys):
        if key in noisy and result.items.get(key) == NOT_MEASURED_ITEM and \
                key not in tests_b and key in tests_a:
            # a dropped or file-changed item is never just noise
            result.items[key] = MISSING
        if key in noisy and result.items.get(key) == NOT_MEASURED_ITEM and \
                key in tests_a and key in tests_b and \
                tests_b[key]["file_sha"] != tests_a[key]["file_sha"]:
            result.items[key] = CHANGED
        if result.items.get(key) not in (NOT_MEASURED_ITEM,):
            if key not in declared_keys and _test_file(key) not in declared_files:
                result.undeclared.append(key)
        elif key in result.waived and key not in declared_keys:
            result.notes.append("`%s` is noisy and waived; the waiver covers its "
                                "result only" % key)
    result.undeclared = sorted(set(result.undeclared))

    found, untried = _planted_findings(record)
    result.planted_checked = found
    if not found:
        for rel in untried:
            result.items.setdefault(rel, NOT_MEASURED_ITEM)

    # The pinned list is file-level; the compare reads it from the diff above.
    changed_files = {_test_file(name) for name in changed_keys if "::" in name}
    if not changed_files <= set(git.get("changed_test_files") or []):
        result.verdict = "FAIL"
        result.reason = "pinned_disagreement"
        result.notes.append("the tests that changed sit in files the diff does "
                            "not change: %s"
                            % sorted(changed_files
                                     - set(git.get("changed_test_files") or [])))
        return result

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
    if counted is None:
        result.verdict = "INCOMPLETE"
        result.reason = "runner_lost"
        result.notes.append("%d attempt(s) lost; a lost runner is INCOMPLETE and "
                            "repeated, not a failed test" % len(lost))
        return result
    if declared or changed_keys or new_skips:
        result.verdict = "PASS"
        result.reason = "declared_changes_present"
        return result
    if tests_a == tests_b and outputs_a == outputs_b:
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
    record = result.record
    sprint = record.get("sprint")
    if not sprint:
        raise AbRefused("record_invalid", "no sprint")
    if result.verdict is None:
        return None
    if result.verdict not in schema.VERDICTS:
        raise AbRefused("verdict_unknown", str(result.verdict))
    if result.problems:
        raise AbRefused("record_invalid", "; ".join(result.problems[:3]))

    git = record["git"]
    runs = record["runs"]
    reference, repeat, candidate = (runs["reference"], runs["repeat"],
                                    runs["candidate"])
    attempts = record["attempts"]
    existing = conn.execute(
        "SELECT id, sprint, a_run, b_run, a_tree_sha, b_tree_sha, verdict FROM "
        "ab_verdicts").fetchall()
    for row in existing:
        same_pair = (row["a_tree_sha"], row["b_tree_sha"]) == (
            reference["tree_sha"], candidate["tree_sha"])
        if row["a_run"] == reference["run_id"] and not same_pair:
            raise AbRefused("already_recorded",
                            f"A run `{row['a_run']}` already carries verdict "
                            f"`{row['id']}`")
        if row["b_run"] == candidate["run_id"] and not same_pair:
            raise AbRefused("already_recorded",
                            f"B run `{row['b_run']}` already carries verdict "
                            f"`{row['id']}`")
        if same_pair:
            if row["verdict"] == "FAIL":
                raise AbRefused("already_recorded",
                                f"the tree pair already carries a FAIL "
                                f"(`{row['id']}`): a re-run on one tree is a flip")
            if row["verdict"] in ("PASS", "NO OUTPUT CHANGE"):
                raise AbRefused("already_recorded",
                                f"the tree pair already carries `{row['verdict']}` "
                                f"(`{row['id']}`)")
    verdict_id = _verdict_id(conn, sprint)
    attempt_no = len(existing) + 1

    def store_run(run: Dict[str, Any], arm: str, status: str,
                  manifest: Dict[str, Any]) -> None:
        row = conn.execute("SELECT arm, tree_sha, manifest_hash, status FROM "
                           "ab_runs WHERE id=?", (run["run_id"],)).fetchone()
        manifest_hash = _manifest_hash(manifest)
        if row is not None:
            if (row["arm"], row["tree_sha"], row["manifest_hash"],
                    row["status"]) == (arm, run["tree_sha"], manifest_hash, status):
                return                    # the same run, already stored: reuse it
            raise AbRefused("run_row_differs",
                            f"run `{run['run_id']}` is stored as "
                            f"{tuple(row)} and this record says "
                            f"{(arm, run['tree_sha'], manifest_hash, status)}")
        conn.execute(
            "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
            "manifest_hash, started_at, ended_at, status) VALUES(?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            (run["run_id"], arm, sprint, attempt_no, run["tree_sha"],
             manifest_hash, run.get("started_at"), run.get("ended_at"), status))

    try:
        conn.execute("BEGIN")
        store_run(reference, "A", "complete", reference)
        store_run(repeat, "A", "complete", repeat)
        for ordinal, attempt in enumerate(attempts, 1):
            manifest = candidate if attempt["run_id"] == candidate["run_id"] \
                else {"tests": {"x": {"result": "pass", "file_sha": "0" * 40}},
                      "outputs": {}}
            store_run({"run_id": attempt["run_id"],
                       "tree_sha": attempt["tree_sha"]},
                      "B", _attempt_status(attempt), manifest)
        conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "noise_floor, compared_paths, declared_changes, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (verdict_id, sprint, reference["run_id"], repeat["run_id"],
             candidate["run_id"], reference["tree_sha"], candidate["tree_sha"],
             attempt_no, result.verdict, 1 if result.planted_checked else 0,
             "repeat", json.dumps(sorted(set(reference.get("outputs") or {}) |
                                         set(candidate.get("outputs") or {}))),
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
                     "base": git.get("base_sha"),
                     "head": git.get("frozen_head"),
                     "attempts": [attempt["run_id"] for attempt in attempts],
                     "trusted": list(result.trusted)})
        ledger.append(conn, event, 0)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return verdict_id


def _manifest_hash(run: Dict[str, Any]) -> str:
    manifest = {"tests": run.get("tests", {}),
                "outputs": run.get("outputs", {})}
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ledger_from(spec) -> Any:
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
    sub = parser.add_subparsers(dest="command", required=True)
    collect_p = sub.add_parser("collect", help="build the record from evidence")
    collect_p.add_argument("--spec", required=True)
    collect_p.add_argument("--out", required=True)
    collect_p.add_argument("--git-only", action="store_true",
                           help="build the git half and name what is missing")
    compare_p = sub.add_parser("compare", help="judge a collected record")
    compare_p.add_argument("--record", required=True)
    compare_p.add_argument("--brief-out")
    compare_p.add_argument("--control")
    compare_p.add_argument("--ledger")
    compare_p.add_argument("--at", default=None)
    compare_p.add_argument("--waiver", action="append", default=[])
    args = parser.parse_args(argv)

    if args.command == "collect":
        try:
            record = collect(args.spec, git_only=args.git_only)
        except AbRefused as exc:
            print(f"{exc.code}: {exc.detail}", file=sys.stderr)
            return 2
        Path(args.out).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                                  encoding="utf-8")
        print("collected %d commit(s), %d run(s), %d input(s) into %s"
              % (len(record["git"]["commits"]), len(record["runs"]),
                 len(record["provenance"]["inputs"]), args.out))
        return 0

    waivers = {}
    for raw in args.waiver:
        item, _, source = raw.partition("=")
        if not item or not source:
            print("waiver_invalid: expected item=owner-source-id", file=sys.stderr)
            return 2
        waivers[item] = source
    try:
        record = _load_record(args.record)
        result = compare(record, waivers=waivers)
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
