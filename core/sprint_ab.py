#!/usr/bin/env python3
"""The sprint A/B compare (plan 4.3 S11-inc, AB-1): `collect` and `compare`.

`collect` builds the record from evidence and judges nothing; `compare` rebuilds
the whole git half with the same functions, plants and measures the difference
itself, and judges. The design is `S11-inc-B-design.md`; this module is its code,
with the git half in `core/ab_git.py`.

What it takes on trust is short, and printed in the verdict: the arms' reports,
the host's saved runs and pinned summary, the restore check, the owner's waivers.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import ab_git  # noqa: E402
import state_schema as schema  # noqa: E402
from ab_git import (AbRefused, BASELINE_GLOB, DECL_ROOT, DERIVED_PATH, KINDS,
                    _rev, _sha256_file, _tree,  # noqa: E402
                    MANIFEST_PATH, SHA40, TEST_GLOBS, baseline_counts,
                    declarations_of, folder_diff, git_facts, manifest_of)

PASS, FAIL, NOT_MEASURED, NO_OUTPUT_CHANGE, INCOMPLETE = schema.VERDICTS
TEST_RESULTS = ("pass", "fail", "skipped", "error")
RUN_STATUSES = ("complete", "incomplete", "failed", "aborted")
ATTEMPT_STATUSES = ("complete", "incomplete")
CONCLUSIONS = ("green", "failed")
HOST_CONCLUSIONS = ("success", "failure", "cancelled", "timed_out")
MAX_LOST_ATTEMPTS = 3
SAME, CHANGED, MISSING, NOT_MEASURED_ITEM, ADDED = (
    "same", "changed", "missing", "not_measured", "added")
TRUSTED = (
    "the arms' test results (each run's own report, hash recorded)",
    "the host's saved run conclusions and whether a run completed a test step",
    "the pinned check's saved summary",
    "the shared-state restore check",
    "the owner's per-item waivers",
)


# ---------------------------------------------------------------------------
# collect


def _load(path, what) -> Any:
    file = Path(path)
    if not file.is_file():
        raise AbRefused(f"{what}_missing", str(file))
    try:
        return json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AbRefused(f"{what}_unreadable", f"{path}: {type(exc).__name__}") from None


def collect(spec_source, git_only: bool = False) -> Dict[str, Any]:
    spec = spec_source if isinstance(spec_source, dict) else _load(spec_source, "spec")
    repo = (spec.get("repo") or {}).get("path")
    base_ref = (spec.get("repo") or {}).get("base_ref")
    head_ref = (spec.get("repo") or {}).get("head_ref")
    if not (repo and base_ref and head_ref):
        raise AbRefused("spec_invalid", "repo.path, base_ref and head_ref")
    inputs: Dict[str, Dict[str, str]] = {}

    def named(label, path):
        data = _load(path, label.replace(".", "_"))
        inputs[label] = {"path": str(path), "sha256": _sha256_file(path) or ""}
        return data

    prs = named("host.pull_requests", spec["host"]["pull_requests"]) \
        if (spec.get("host") or {}).get("pull_requests") else []
    if not isinstance(prs, list):
        raise AbRefused("spec_invalid", "host.pull_requests is not a list")
    facts = git_facts(repo, base_ref, head_ref, prs)
    manifest = manifest_of(repo, facts["base_sha"], facts["frozen_head"])
    declarations = declarations_of(repo, facts["frozen_head"], prs,
                                   facts["files"]["head"],
                                   facts["first_parent_merges"])
    counts = {"base": baseline_counts(repo, facts["base_sha"]),
              "head": baseline_counts(repo, facts["frozen_head"])}

    runs: Dict[str, Any] = {}
    for arm in (() if git_only else ("reference", "repeat", "candidate")):
        arm_spec = (spec.get("runs") or {}).get(arm) or {}
        results = named("runs.%s.tests" % arm, arm_spec.get("tests")) \
            if arm_spec.get("tests") else {}
        if not isinstance(results, dict) or not results:
            raise AbRefused("spec_invalid", f"runs.{arm}.tests names no results")
        rev = facts["base_sha"] if arm in ("reference", "repeat") \
            else facts["frozen_head"]
        blobs = facts["files"]["base"] if arm in ("reference", "repeat") \
            else facts["files"]["head"]
        tests = {}
        for name, value in results.items():
            if not isinstance(value, dict) or "result" not in value:
                raise AbRefused("spec_invalid", f"{arm}: {name} has no result")
            file = name.split("::", 1)[0]
            if file not in blobs:
                raise AbRefused("test_file_missing", f"{arm}: {file} at {rev[:7]}")
            tests[name] = {"result": value["result"], "file_sha": blobs[file]}
        outputs = arm_spec.get("outputs")
        folder = {}
        if outputs:
            for rel, path in _flat(outputs).items():
                folder[rel] = _sha256_file(path) or ""
            if not folder:
                raise AbRefused("outputs_empty", f"{arm}: {outputs}")
            inputs["runs.%s.outputs" % arm] = {"path": str(outputs),
                                               "sha256": _digest(folder)}
        runs[arm] = {"run_id": arm_spec.get("run_id") or arm,
                     "tree_sha": facts["base_tree_sha"] if arm != "candidate"
                     else facts["head_tree_sha"],
                     "status": "complete", "tests": tests, "outputs": folder,
                     "manifest_sha256": manifest["sha256"]}
        if arm == "candidate":
            runs[arm]["frozen_head"] = facts["frozen_head"]

    host_spec = spec.get("host") or {}
    host_runs = []
    if host_spec.get("runs"):
        for run in named("host.runs", host_spec["runs"]) or []:
            if not isinstance(run, dict) or not SHA40.match(str(run.get("sha") or "")):
                raise AbRefused("host_invalid", "a host run has no commit sha")
            host_runs.append({"run_id": str(run.get("run_id")), "sha": run["sha"],
                              "conclusion": run.get("conclusion"),
                              "completed_test_step": bool(
                                  run.get("completed_test_step", True))})
    pinned = {"source": "git diff (the pinned workflow's own command)",
              "test_files_changed": facts["changed_test_files"],
              "test_files_deleted": facts["deleted_test_files"],
              "baseline_files": facts["baseline_files"]}
    restore = spec.get("shared_state") or {}
    admission = spec.get("admission") or {}
    main_tree = admission.get("main_tree_sha")
    if not main_tree and admission.get("main_ref"):
        main_tree = _tree(repo, _rev(repo, admission["main_ref"]))
    record = {
        "schema_version": 3,
        "sprint": spec.get("sprint"),
        "provenance": {"repo": {"path": str(repo), "base_ref": base_ref,
                                "head_ref": head_ref},
                       "inputs": inputs, "collected_at": spec.get("at")},
        "git": facts,
        "admission": {"main_tree_sha": main_tree,
                      "main_ref": admission.get("main_ref")},
        "manifest": manifest,
        "baseline_counts": counts,
        "runs": runs,
        "attempts": list(spec.get("attempts") or []),
        "prs": [{"number": pr.get("number"),
                 "merge_sha": pr.get("merge_commit_sha"),
                 "head_sha": pr.get("head_sha")} for pr in prs],
        "declarations": declarations,
        "host": {"runs": host_runs},
        "pinned_check": pinned,
        "shared_state": {"restore": {"ok": bool(restore.get("ok")),
                                     "detail": restore.get("detail")}},
        "history": spec.get("history") or {},
        "trusted": list(TRUSTED),
    }
    if spec.get("waivers"):
        record["waivers"] = named("waivers", spec["waivers"])
    return record


def _flat(root) -> Dict[str, Path]:
    base = Path(root)
    if not base.is_dir():
        return {}
    return {path.relative_to(base).as_posix(): path
            for path in sorted(base.rglob("*")) if path.is_file()}


def _digest(folder: Dict[str, str]) -> str:
    payload = json.dumps(folder, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# compare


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
    planted: List[str] = field(default_factory=list)
    quarantined: bool = False
    waived: Dict[str, str] = field(default_factory=dict)
    diff: Optional[Dict[str, str]] = None
    trusted: Tuple[str, ...] = TRUSTED

    def brief(self) -> str:
        data = self.record
        git = data.get("git") or {}
        runs = data.get("runs") or {}
        manifest = data.get("manifest") or {}
        lines = ["# Sprint %s A/B brief" % (data.get("sprint") or "?"), "",
                 "| item | value |", "|---|---|",
                 "| base | `%s` (tree `%s`) |" % (git.get("base_sha"),
                                                 git.get("base_tree_sha")),
                 "| tree A ran on | `%s` |" % (runs.get("reference") or {}).get("tree_sha"),
                 "| `main`'s tree at admission | `%s` |"
                 % (data.get("admission") or {}).get("main_tree_sha"),
                 "| frozen head | `%s` (tree `%s`) |" % (git.get("frozen_head"),
                                                         git.get("head_tree_sha")),
                 "| the counted B run | `%s` |"
                 % (runs.get("candidate") or {}).get("run_id"),
                 "| manifest | `%s` (read at the %s) |"
                 % (manifest.get("path"), manifest.get("source")),
                 "| where the compare ran from | %s |"
                 % data.get("runs_from", "the candidate tree (AB-1 R17 iii: "
                                         "Detect)")]
        lines += ["", "## Commits outside every merge"]
        out = {sha: row for sha, row in (git.get("attribution") or {}).items()
               if row.get("kind") == "out_of_merge"}
        if not out:
            lines.append("- none")
        for sha, row in sorted(out.items()):
            lines.append("- `%s`: %s" % (sha, ", ".join("`%s`" % f
                                                        for f in row.get("files") or [])))
        lines += ["", "## Attempts on the frozen head"]
        for attempt in self.attempts:
            host = attempt.get("host") or {}
            lines.append("- `%s` head `%s` tree `%s`: %s / %s (host: %s, test step: %s)"
                         % (attempt.get("run_id"), str(attempt.get("head"))[:7],
                            str(attempt.get("tree_sha"))[:7], attempt.get("status"),
                            attempt.get("conclusion"), host.get("conclusion", "?"),
                            host.get("completed_test_step", "?")))
        lines += ["", "## Pinned check"]
        pinned = data.get("pinned_check") or {}
        for path in pinned.get("test_files_changed") or []:
            lines.append("- test file changed: `%s`" % path)
        for path in pinned.get("test_files_deleted") or []:
            lines.append("- test file deleted: `%s`" % path)
        for path in pinned.get("baseline_files") or []:
            lines.append("- outside the test set, named only: `%s`" % path)
        lines += ["", "## Declarations"]
        for row in data.get("declarations") or []:
            lines.append("- `%s` (%s): %s" % (row.get("path"), row.get("registered"),
                                              ", ".join("%s %s" % (e["kind"], e["test"])
                                                        for e in row.get("entries") or [])
                                              or "nothing declared"))
        if self.items:
            lines += ["", "## Per-item results"]
            for path, item in sorted(self.items.items()):
                if item != SAME:
                    lines.append("- `%s`: %s" % (path, item))
        if self.waived:
            lines += ["", "## Waived items"]
            for item, source in sorted(self.waived.items()):
                lines.append("- `%s`: waived, source `%s`" % (item, source))
        for problem in self.problems:
            lines.append("- problem: %s" % problem)
        for note in self.notes:
            lines.append("- %s" % note)
        lines += ["", "## What this verdict takes on trust"]
        lines += ["- %s" % item for item in self.trusted]
        lines += ["", "## Verdict", "",
                  "%s%s" % (self.verdict or "NO VERDICT",
                            " (%s)" % self.reason if self.reason else "")]
        if self.quarantined:
            lines.append("The gate is quarantined: a flip on one tree is not a pass.")
        return "\n".join(lines)


def _sha(value) -> bool:
    return isinstance(value, str) and bool(SHA40.match(value))


def _nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _attribution(record) -> Dict[str, Dict[str, Any]]:
    return dict((record.get("git") or {}).get("attribution") or {})


def _test_files_at(blobs: Dict[str, str]) -> List[str]:
    return sorted(path for path in blobs
                  if path.endswith(".py") and ("/tests/" in path))


def _suite_of(path: str) -> str:
    return path.rsplit("/tests/", 1)[0] + "/tests" if "/tests/" in path else ""


def _results_problems(arm: str, run: Dict[str, Any], blobs: Dict[str, str],
                      counts: Dict[str, int], manifest: Dict[str, Any]) -> List[str]:
    """Every suite's result count is its `ran`; every test file has a result."""
    out = []
    tests = run.get("tests") or {}
    for name, value in tests.items():
        if value.get("result") not in TEST_RESULTS:
            out.append("%s: %s has result %r" % (arm, name, value.get("result")))
        if name.split("::", 1)[0] not in blobs:
            out.append("%s: %s is not at this arm's revision"
                       % (arm, name.split("::", 1)[0]))
    seen = {name.split("::", 1)[0] for name in tests}
    suites = set(manifest.get("suites") or [])
    for file in _test_files_at(blobs):
        suite = _suite_of(file)
        if suite in suites and file not in seen:
            out.append("%s: %s has no result in this arm" % (arm, file))
    for suite in sorted(suites):
        expected = counts.get(suite)
        if expected is None:
            out.append("%s: suite %s is not in the baseline at this revision"
                       % (arm, suite))
            continue
        got = sum(1 for name in tests if _suite_of(name.split("::", 1)[0]) == suite)
        if got != expected:
            out.append("%s: suite %s has %d results, its baseline ran %d"
                       % (arm, suite, got, expected))
    return out


def validate(record) -> List[str]:
    problems: List[str] = []
    if record.get("schema_version") != 3:
        problems.append("schema_version is not 3: not a collected record")
    if not _nonempty(record.get("sprint")):
        problems.append("sprint is empty")
    git = record.get("git") or {}
    for key in ("base_sha", "base_tree_sha", "frozen_head", "head_tree_sha"):
        if not _sha(git.get(key)):
            problems.append("git.%s is absent or not a sha" % key)
    commits = git.get("commits")
    if not isinstance(commits, list) or not commits:
        problems.append("git.commits is empty")
    elif git.get("frozen_head") not in commits:
        problems.append("git.commits does not hold the frozen head")
    if not isinstance((git.get("derived") or {}).get("paths"), list):
        problems.append("git.derived.paths is not a list")
    admission = record.get("admission") or {}
    if not _sha(admission.get("main_tree_sha")):
        problems.append("admission.main_tree_sha is absent")
    manifest = record.get("manifest") or {}
    if not isinstance(manifest.get("suites"), list) or not manifest["suites"]:
        problems.append("manifest.suites is empty")
    if manifest.get("source") not in ("base", "head"):
        problems.append("manifest.source is not base or head")
    counts = record.get("baseline_counts") or {}
    for side in ("base", "head"):
        if not isinstance(counts.get(side), dict) or not counts[side]:
            problems.append("baseline_counts.%s is empty" % side)
    runs = record.get("runs") or {}
    for arm in ("reference", "repeat", "candidate"):
        run = runs.get(arm)
        if not isinstance(run, dict):
            problems.append("runs.%s is missing" % arm)
            continue
        for key in ("run_id", "tree_sha", "status", "tests", "outputs"):
            if key not in run:
                problems.append("runs.%s.%s is missing" % (arm, key))
        if run.get("status") not in RUN_STATUSES:
            problems.append("runs.%s.status %r" % (arm, run.get("status")))
        if not run.get("tests"):
            problems.append("runs.%s.tests is empty" % arm)
        if not run.get("outputs"):
            problems.append("runs.%s.outputs is empty" % arm)
        if run.get("manifest_sha256") != manifest.get("sha256"):
            problems.append("runs.%s was not run on this manifest" % arm)
    if problems:
        return problems
    if runs["reference"]["tree_sha"] != git["base_tree_sha"]:
        problems.append("runs.reference.tree_sha is not the base tree")
    if runs["repeat"]["tree_sha"] != git["base_tree_sha"]:
        problems.append("runs.repeat.tree_sha is not the base tree")
    if runs["candidate"]["tree_sha"] != git["head_tree_sha"]:
        problems.append("runs.candidate.tree_sha is not the head tree")
    if runs["candidate"].get("frozen_head") != git["frozen_head"]:
        problems.append("runs.candidate.frozen_head is not the frozen head")
    if runs["repeat"]["run_id"] == runs["reference"]["run_id"]:
        problems.append("runs.repeat reuses the reference's run id")
    if git["base_tree_sha"] != admission["main_tree_sha"]:
        problems.append("stale_a: A ran on another tree than main's at admission")
    attempts = record.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        problems.append("attempts is empty")
        attempts = []
    seen = set()
    for index, attempt in enumerate(attempts):
        if not isinstance(attempt, dict):
            problems.append("attempts[%d] is not an object" % index)
            continue
        if not _nonempty(attempt.get("run_id")):
            problems.append("attempts[%d].run_id is empty" % index)
        if not _sha(attempt.get("head")) or not _sha(attempt.get("tree_sha")):
            problems.append("attempts[%d] has no head or tree sha" % index)
        if attempt.get("status") not in ATTEMPT_STATUSES:
            problems.append("attempts[%d].status %r" % (index, attempt.get("status")))
        if attempt.get("conclusion") not in CONCLUSIONS:
            problems.append("attempts[%d].conclusion %r"
                            % (index, attempt.get("conclusion")))
        if attempt.get("head") == git["frozen_head"] and \
                attempt.get("tree_sha") != git["head_tree_sha"]:
            problems.append("attempts[%d] is on the frozen head with another tree"
                            % index)
        if attempt.get("run_id") in seen:
            problems.append("attempts[%d].run_id is used twice" % index)
        seen.add(attempt.get("run_id"))
    if attempts and (runs.get("candidate") or {}).get("run_id") not in seen:
        problems.append("the candidate run is not among the attempts")
    host = record.get("host") or {}
    if not isinstance(host.get("runs"), list) or not host["runs"]:
        problems.append("host.runs is empty")
    for index, run in enumerate(host.get("runs") or []):
        if not isinstance(run, dict) or not _sha(run.get("sha")):
            problems.append("host.runs[%d] has no sha" % index)
        elif run.get("conclusion") not in HOST_CONCLUSIONS:
            problems.append("host.runs[%d].conclusion %r"
                            % (index, run.get("conclusion")))
    if not any(run.get("sha") == git["frozen_head"]
               for run in host.get("runs") or [] if isinstance(run, dict)):
        problems.append("no host run for the frozen head")
    pinned = record.get("pinned_check") or {}
    for key in ("test_files_changed", "test_files_deleted"):
        if not isinstance(pinned.get(key), list):
            problems.append("pinned_check.%s is missing" % key)
    restore = ((record.get("shared_state") or {}).get("restore") or {})
    if restore.get("ok") is not True:
        problems.append("restore_failed: the shared state was not restored (%s)"
                        % (restore.get("detail") or "no check"))
    if not isinstance(record.get("prs"), list) or not record["prs"]:
        problems.append("prs is empty")
    if not isinstance(record.get("declarations"), list):
        problems.append("declarations is not a list")
    return problems


def _plant(reference_outputs: Dict[str, str], arm_dir: str) -> Tuple[bool, List[str]]:
    """For each manifest path: copy A's folder, change that file, diff the two."""
    if not reference_outputs or not Path(arm_dir).is_dir():
        return False, sorted(reference_outputs) or ["(no path)"]
    files = _flat(arm_dir)
    untried = []
    work = Path(tempfile.mkdtemp(prefix="s11-plant-"))
    try:
        planted = work / "planted"
        shutil.copytree(arm_dir, planted)   # one copy, one changed file per path
        for rel in sorted(reference_outputs):
            if rel not in files:
                untried.append(rel)
                continue
            target = planted / rel
            original = target.read_bytes()
            try:
                target.write_bytes(original + bytes([10]) + b"planted" + bytes([10]))
                changed = sorted(path for path, state
                                 in folder_diff(arm_dir, planted).items()
                                 if state != "same")
                if changed != [rel]:
                    untried.append(rel)
            except OSError:
                untried.append(rel)
            finally:
                target.write_bytes(original)
    except OSError:
        return False, sorted(reference_outputs)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return (not untried), untried


def _output_dir(record, arm: str) -> str:
    item = ((record.get("provenance") or {}).get("inputs") or {}).get(
        "runs.%s.outputs" % arm) or {}
    return item.get("path") or ""


def compare(record_source, waivers: Optional[Dict[str, str]] = None) -> Result:
    record = record_source if isinstance(record_source, dict) else _load(
        record_source, "record")
    result = Result(record=record, verdict=NOT_MEASURED)
    result.waived = dict(waivers or record.get("waivers") or {})
    if not all(_nonempty(source) for source in result.waived.values()):
        result.problems.append("a waiver carries no owner source id")
        result.reason = "invalid_waiver"
        return result
    problems = validate(record)
    if problems:
        result.problems = problems
        result.reason = ("stale_a" if any(p.startswith("stale_a") for p in problems)
                         else "restore_failed" if any(
                             p.startswith("restore_failed") for p in problems)
                         else "record_invalid")
        return result

    git = record["git"]
    runs = record["runs"]
    reference, repeat, candidate = runs["reference"], runs["repeat"], runs["candidate"]
    manifest = record["manifest"]
    counts = record["baseline_counts"]
    repo = record["provenance"]["repo"]["path"]

    # the whole git half, rebuilt with the same function, then equality
    try:
        facts = git_facts(repo, git["base_sha"], git["frozen_head"],
                          record.get("prs") or [])
    except AbRefused as exc:
        result.problems.append(f"{exc.code}: {exc.detail}")
        result.reason = "diff_unreadable"
        return result
    for key in ("changed_test_files", "deleted_test_files", "derived",
                "attribution", "commits", "base_tree_sha", "head_tree_sha"):
        if git.get(key) != facts[key]:
            result.problems.append("git.%s differs from the repository" % key)
    if result.problems:
        result.reason = "record_disagrees_with_git"
        return result

    # every output folder is hashed again: a record may not carry other hashes
    for arm in ("reference", "repeat", "candidate"):
        folder = _flat(_output_dir(record, arm))
        hashes = {rel: _sha256_file(path) or "" for rel, path in folder.items()}
        if not folder or hashes != runs[arm]["outputs"]:
            result.problems.append(
                "runs.%s.outputs does not match the folder: recorded %d path(s), "
                "on disk %d" % (arm, len(runs[arm]["outputs"]), len(folder)))
    if result.problems:
        result.reason = "outputs_disagree"
        return result

    for merge in git["first_parent_merges"]:
        if merge.get("pr") is None:
            result.problems.append("merge %s has no PR in the host's list"
                                   % merge["merge_sha"])
    for sha, row in sorted(git["attribution"].items()):
        if row.get("kind") == "unattributed":
            result.problems.append("unattributed_commit: %s (%s)"
                                   % (sha, ", ".join(row.get("files") or [])))
        elif row.get("kind") == "out_of_merge":
            result.notes.append("commit %s is outside every PR merge and touches "
                                "only the derived list: %s"
                                % (sha, ", ".join(row.get("files") or [])))
    if result.problems:
        result.reason = "unattributed_commit"
        return result

    for arm, side in (("reference", "base"), ("repeat", "base"),
                      ("candidate", "head")):
        blobs = facts["files"][side]
        problems = _results_problems(arm, runs[arm], blobs, counts[side], manifest)
        if problems:
            result.problems.extend(problems)
    if result.problems:
        result.reason = "results_short"
        return result

    # attempts: linked to the host, flips, the cap
    host_by_id = {run.get("run_id"): run for run in record["host"]["runs"]
                  if isinstance(run, dict)}
    by_sha = {}
    for run in record["host"]["runs"]:
        if isinstance(run, dict):
            by_sha.setdefault(run.get("sha"), []).append(run)
    starred = [a for a in record["attempts"] if a["head"] == git["frozen_head"]]
    complete, lost = [], []
    for attempt in starred:
        if attempt["status"] != "complete":
            lost.append(attempt)
            continue
        host = host_by_id.get(attempt.get("host_run"))
        if host is None:
            options = by_sha.get(attempt.get("head")) or []
            host = options[0] if options else None
        if host is None:
            result.problems.append("attempt %s is linked to no host run"
                                   % attempt["run_id"])
            continue
        attempt["host"] = host
        if host.get("conclusion") != "success" and not host.get("completed_test_step"):
            lost.append(attempt)
        else:
            complete.append(attempt)
    result.attempts = record["attempts"]
    if result.problems:
        result.reason = "record_invalid"
        return result
    if len(lost) > MAX_LOST_ATTEMPTS:
        result.problems.append("%d lost attempts, the plan allows %d"
                               % (len(lost), MAX_LOST_ATTEMPTS))
        result.reason = "attempts_exhausted"
        return result
    conclusions = {a["conclusion"] for a in complete}
    if len(conclusions) > 1:
        result.verdict = FAIL
        result.reason = "same_tree_flip"
        result.quarantined = True
        return result
    if conclusions == {"failed"}:
        result.verdict = FAIL
        result.reason = "b_failed"
        return result
    counted = next((a for a in complete if a["conclusion"] == "green"), None)
    if counted is not None and (counted.get("host") or {}).get("conclusion") != "success":
        result.verdict = FAIL
        result.reason = "pinned_disagreement"
        result.notes.append("the counted attempt's host run ended %s"
                            % (counted.get("host") or {}).get("conclusion"))
        return result

    # the pinned check's list, on the test files only
    pinned = record["pinned_check"]
    live_changed = set(git["changed_test_files"])
    live_deleted = set(git["deleted_test_files"])
    if set(pinned.get("test_files_changed") or []) != live_changed \
            or set(pinned.get("test_files_deleted") or []) != live_deleted:
        result.verdict = FAIL
        result.reason = "pinned_disagreement"
        result.notes.append("pinned check: changed %s deleted %s; the diff: "
                            "changed %s deleted %s"
                            % (sorted(pinned.get("test_files_changed") or []),
                               sorted(pinned.get("test_files_deleted") or []),
                               sorted(live_changed), sorted(live_deleted)))
        return result
    for path in pinned.get("baseline_files") or []:
        result.notes.append("the pinned check also lists `%s`: outside the test "
                            "files, named only" % path)

    # the planted difference: planted and measured here, per manifest path
    found, untried = _plant(reference["outputs"], _output_dir(record, "reference"))
    result.planted_checked = found
    result.planted = sorted(reference["outputs"])
    for rel in untried:
        result.items.setdefault(rel, NOT_MEASURED_ITEM)

    tests_a, tests_b, tests_r = reference["tests"], candidate["tests"], repeat["tests"]
    failing = sorted(name for name, value in tests_b.items()
                     if value.get("result") in ("fail", "error"))
    if failing:
        result.verdict = FAIL
        result.reason = "b_test_not_green"
        result.undeclared = failing
        for name in failing:
            result.items[name] = CHANGED
        return result
    bad_a = sorted(name for name, value in tests_a.items()
                   if value.get("result") in ("fail", "error"))
    if bad_a:
        result.problems.append("the reference run is not green: %s" % bad_a[:3])
        result.reason = "record_invalid"
        return result

    declared = []
    for row in record.get("declarations") or []:
        for entry in row.get("entries") or []:
            declared.append({"pr": row["pr"], "registered": row["registered"],
                             "path": row["path"], "test": entry["test"],
                             "kind": entry["kind"]})
    result.declared = declared
    pre = [row for row in declared if row["registered"] == "preregistered"]
    late = [row for row in declared if row["registered"] == "late"]

    # two directions over tests and outputs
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
    outputs_a, outputs_b = reference["outputs"], candidate["outputs"]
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
    for name, value in tests_a.items():
        other = tests_r.get(name)
        if other is None or other.get("result") != value.get("result") \
                or other.get("file_sha") != value.get("file_sha"):
            result.items[name] = NOT_MEASURED_ITEM
    for rel, value in outputs_a.items():
        if repeat["outputs"].get(rel) != value:
            result.items[rel] = NOT_MEASURED_ITEM

    kinds_for = {MISSING: ("dropped",), ADDED: ("added",),
                 CHANGED: ("changed", "renamed", "newly_skipped")}
    undeclared = []
    for key in sorted(changed_keys):
        item = result.items.get(key)
        if item == NOT_MEASURED_ITEM:
            continue
        if not any(row["kind"] in kinds_for.get(item, ())
                   and row["test"] in (key, key.split("::", 1)[0]) for row in pre):
            undeclared.append(key)
    missing_declared = []
    blobs_base, blobs_head = facts["files"]["base"], facts["files"]["head"]
    for row in pre:
        name = row["test"]
        if row["kind"] == "added":
            if name.endswith(".py"):
                present = name in blobs_head and name not in blobs_base
            else:
                present = name in tests_b and name not in tests_a
            if not present:
                missing_declared.append(name)
        if row["kind"] == "changed":
            same_file = tests_b.get(name, {}).get("file_sha") == \
                tests_a.get(name, {}).get("file_sha")
            same_result = tests_b.get(name, {}).get("result") == \
                tests_a.get(name, {}).get("result")
            if name not in tests_b or (same_file and same_result):
                missing_declared.append(name)
        if row["kind"] in ("dropped", "renamed") and name in tests_b:
            missing_declared.append(name)
        if row["kind"] == "newly_skipped" \
                and tests_b.get(name, {}).get("result") != "skipped":
            missing_declared.append(name)
    result.missing_declared = sorted(set(missing_declared))
    late_items = set()
    for row in late:
        targets = {row["test"], row["test"].split("::", 1)[0]}
        if row["test"].endswith(".py"):
            targets |= {name for name in result.items
                        if name.split("::", 1)[0] == row["test"]}
        for name in targets:
            if name in result.items:
                result.items[name] = NOT_MEASURED_ITEM
                late_items.add(name)
        result.notes.append("a late declaration (%s) leaves `%s` not measured; it "
                            "needs the owner's waiver for that file"
                            % (row["path"], row["test"]))

    # a waiver covers one item: not measured, missing, or changed/added undeclared
    waivable = set(undeclared) | {name for name, item in result.items.items()
                                  if item in (NOT_MEASURED_ITEM, MISSING)}
    for item in sorted(result.waived):
        if item not in waivable:
            result.problems.append("waiver for `%s`, which is not a not-measured, "
                                   "missing or undeclared item" % item)
    if result.problems:
        result.reason = "invalid_waiver"
        result.verdict = NOT_MEASURED
        return result
    result.undeclared = sorted(name for name in undeclared
                               if name not in result.waived
                               and name not in late_items)

    if result.missing_declared:
        result.verdict = FAIL
        result.reason = "declared_change_missing"
        return result
    if result.undeclared:
        result.verdict = FAIL
        result.reason = ("undeclared_drop"
                         if any(result.items.get(name) == MISSING
                                for name in result.undeclared)
                         else "undeclared_change")
        return result
    if not found:
        result.verdict = NOT_MEASURED
        result.reason = "planted_not_tried"
        return result
    unwaived = sorted(name for name, item in result.items.items()
                      if item in (NOT_MEASURED_ITEM, MISSING)
                      and name not in result.waived)
    if unwaived:
        result.verdict = NOT_MEASURED
        result.reason = ("late_declaration" if late_items
                         and set(unwaived) <= late_items else "noise_floor")
        return result
    if counted is None:
        result.verdict = INCOMPLETE
        result.reason = "runner_lost"
        return result
    if declared or changed_keys:
        result.verdict = PASS
        result.reason = "declared_changes_present"
        return result
    result.verdict = NO_OUTPUT_CHANGE
    result.reason = "no_output_change_or_none_declared"
    return result


def _existing(conn, run_id):
    try:
        row = conn.execute("SELECT arm, tree_sha, manifest_hash, status "
                           "FROM ab_runs WHERE id=?", (run_id,)).fetchone()
    except Exception:
        return None
    return None if row is None else tuple(row)


def store(result: Result, ledger, conn, verdict_id: str, sprint: str,
          at: str = "") -> Dict[str, Any]:
    """Every attempt as an ab run, then the verdict: one transaction, nothing else.

    The ledger is asked, never bypassed: a refusal is raised as AbRefused and
    rolled back, so a refused verdict leaves no run row either. A repeated call
    with the same verdict id is one row.
    """
    verdict = result.verdict
    if verdict not in schema.VERDICTS:
        raise AbRefused("verdict_invalid", str(verdict))
    if conn.execute("SELECT 1 FROM ab_verdicts WHERE id=?",
                    (verdict_id,)).fetchone() is not None:
        return {"verdict_id": verdict_id, "stored": False, "reason": "already"}
    record = result.record
    runs = record.get("runs") or {}
    arms = (("reference", "A", 1), ("repeat", "A", 2), ("candidate", "B", 1))
    written = []
    try:
        conn.execute("BEGIN")
        for name, arm, attempt in arms:
            run = runs.get(name) or {}
            if not run.get("run_id"):
                continue
            key = (arm, run.get("tree_sha"), run.get("manifest_sha256"))
            seen = _existing(conn, run["run_id"])
            if seen is not None:
                if seen[:3] == key:
                    continue                      # the same run, reused
                raise AbRefused("ab_run_differs", run["run_id"])
            status = "complete" if run.get("status") == "complete" else "incomplete"
            ledger.record_ab_run(conn, run["run_id"], arm, run.get("tree_sha"),
                                 run.get("manifest_sha256"), sprint=sprint,
                                 attempt_no=attempt, status=status, at=at)
            written.append(run["run_id"])
        reference = runs.get("reference") or {}
        paths = sorted(set(reference.get("tests") or {})
                       | set(reference.get("outputs") or {}))
        items = [(None, path, result.items.get(path, SAME)) for path in paths]
        waivers = [(item, source, "waived by %s" % source)
                   for item, source in sorted(result.waived.items())]
        declared = [row["test"] for row in result.declared
                    if row.get("registered") == "preregistered"]
        ledger.record_verdict(
            conn, verdict_id, sprint, reference.get("run_id"),
            reference.get("tree_sha"), verdict, paths or ["(none)"],
            b_run=(runs.get("candidate") or {}).get("run_id"),
            b_tree_sha=(runs.get("candidate") or {}).get("tree_sha"),
            a_repeat_run=(runs.get("repeat") or {}).get("run_id"),
            planted_checked=1 if result.planted_checked else 0,
            noise_floor=0 if result.planted_checked else None,
            declared_changes=declared, items=items, waivers=waivers, at=at)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"verdict_id": verdict_id, "stored": True, "runs": written}


def main(argv=None) -> int:
    """`collect`, `compare`, `declare`: one command per step of a sprint's A/B."""
    parser = argparse.ArgumentParser(
        prog="sprint_ab", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    grab = sub.add_parser("collect", help="build the record from evidence")
    grab.add_argument("spec")
    grab.add_argument("--out", required=True)
    grab.add_argument("--git-only", action="store_true")
    judge = sub.add_parser("compare", help="judge a collected record")
    judge.add_argument("record")
    judge.add_argument("--brief-out")
    judge.add_argument("--json-out")
    judge.add_argument("--waiver", action="append", default=[], metavar="ITEM=SOURCE")
    write = sub.add_parser("declare", help="a step's declaration file, from its diff")
    write.add_argument("--repo", default=".")
    write.add_argument("--base", required=True)
    write.add_argument("--head", required=True)
    write.add_argument("--pr", required=True)
    write.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "collect":
            record = collect(args.spec, git_only=args.git_only)
            Path(args.out).write_text(json.dumps(record, indent=2) + "\n",
                                      encoding="utf-8")
            print("record written to %s: %d commit(s) from %s, frozen head %s"
                  % (args.out, len(record["git"]["commits"]),
                     record["git"]["base_sha"][:7], record["git"]["frozen_head"][:7]))
            return 0
        if args.command == "compare":
            waivers: Dict[str, str] = {}
            for item in args.waiver:
                key, sep, source = item.partition("=")
                if not sep or not key.strip() or not source.strip():
                    raise AbRefused("waiver_invalid", "--waiver needs ITEM=SOURCE")
                waivers[key.strip()] = source.strip()
            result = compare(args.record, waivers=waivers)
            text = result.brief()
            if args.brief_out:
                Path(args.brief_out).write_text(text + "\n", encoding="utf-8")
            if args.json_out:
                Path(args.json_out).write_text(json.dumps({
                    "verdict": result.verdict, "reason": result.reason,
                    "items": result.items, "undeclared": result.undeclared,
                    "missing_declared": result.missing_declared,
                    "waived": result.waived, "planted": result.planted,
                    "planted_checked": result.planted_checked,
                    "problems": result.problems, "notes": result.notes,
                    "trusted": list(result.trusted)}, indent=2) + "\n",
                    encoding="utf-8")
            print(text)
            if result.verdict == FAIL:
                return 1
            if result.verdict in (PASS, NO_OUTPUT_CHANGE):
                return 0
            return 3
        declared = ab_git.declare(args.repo, args.base, args.head, args.pr,
                                  write=args.write)
        print(json.dumps(declared, indent=2))
        return 0
    except AbRefused as exc:
        print(json.dumps({"refused": exc.code, "detail": exc.detail}),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
