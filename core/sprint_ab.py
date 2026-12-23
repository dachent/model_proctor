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
from ab_git import (AbRefused, BASELINE_GLOB, DECL_ROOT, DERIVED_PATH, HEX,
                    KINDS, MANIFEST_PATH, SHA40, TEST_GLOBS, _rev,
                    _blob_text, _sha256_file, _tree, baseline_counts,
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


def _tests_dir_files(repo, rev: str, blobs: Dict[str, str]) -> Dict[str, str]:
    """Every file under a tests folder at this revision, by path, with its blob id."""
    return {path: blob for path, blob in blobs.items() if "/tests/" in path}


def collect(spec_source, git_only: bool = False) -> Dict[str, Any]:
    """The record: the spec, each named input with its sha256, and what was derived."""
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

    runs: Dict[str, Any] = {}
    for arm in (() if git_only else ("reference", "repeat", "candidate")):
        arm_spec = (spec.get("runs") or {}).get(arm) or {}
        report_path = arm_spec.get("report")
        if not report_path:
            raise AbRefused("spec_invalid", "runs.%s.report" % arm)
        report = load_run(report_path, arm)
        inputs["runs.%s.report" % arm] = {"path": str(report_path),
                                          "sha256": _sha256_file(report_path) or ""}
        side = "base" if arm in ("reference", "repeat") else "head"
        wanted_tree = facts["base_tree_sha"] if side == "base" else facts["head_tree_sha"]
        if report["tree_sha"] != wanted_tree:
            raise AbRefused("run_elsewhere", "%s names tree %s, git has %s"
                            % (arm, report["tree_sha"][:7], wanted_tree[:7]))
        if report.get("manifest_sha256") != manifest["sha256"]:
            raise AbRefused("run_manifest_differs",
                            "%s was run on another manifest" % arm)
        blobs = facts["files"][side]
        tests = {name: (value.get("result") if isinstance(value, dict) else value)
                 for name, value in report["tests"].items()}
        files = {}
        revision = facts["base_sha"] if side == "base" else facts["frozen_head"]
        for path in _tests_dir_files(repo, revision, blobs):
            text = _blob_text(repo, revision, path)
            if text is not None:
                files[path] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        folder = report["outputs"]
        outputs = files_of(folder) if isinstance(folder, str) else dict(folder or {})
        runs[arm] = {"run_id": report["run_id"], "sha": report["sha"],
                     "tree_sha": report["tree_sha"],
                     "manifest_sha256": report["manifest_sha256"],
                     "status": report["status"], "tests": tests,
                     "files": files, "outputs": outputs, "folder": folder}

    host_spec = spec.get("host") or {}
    host_runs = []
    if host_spec.get("runs"):
        saved = named("host.runs", host_spec["runs"])
        host_list = saved.get("workflow_runs") if isinstance(saved, dict) else saved
        if not isinstance(host_list, list):
            raise AbRefused("host_invalid", "the host file holds no run list")
        for run in host_list:
            if not isinstance(run, dict):
                raise AbRefused("host_invalid", "a host run is not an object")
            sha = run.get("head_sha") or run.get("sha")
            if not SHA40.match(str(sha or "")):
                raise AbRefused("host_invalid", "a host run has no commit sha")
            one = dict(run)
            one["head_sha"] = sha
            one["run_id"] = str(run.get("run_id") or run.get("id") or "")
            if not one["run_id"]:
                raise AbRefused("host_invalid", "a host run has no id")
            host_runs.append(one)
    restore = spec.get("shared_state") or {}
    admission = spec.get("admission") or {}
    main_tree = admission.get("main_tree_sha")
    if not main_tree and admission.get("main_ref"):
        main_tree = _tree(repo, _rev(repo, admission["main_ref"]))
    return {
        "schema_version": 3,
        "sprint": spec.get("sprint"),
        "spec": {key: spec[key] for key in spec if key != "at"},
        "provenance": {"repo": {"path": str(repo), "base_ref": base_ref,
                                "head_ref": head_ref},
                       "inputs": inputs, "collected_at": spec.get("at")},
        "git": facts,
        "admission": {"main_tree_sha": main_tree,
                      "main_ref": admission.get("main_ref")},
        "manifest": manifest,
        "runs": runs,
        "prs": [{"number": pr.get("number"),
                 "merge_sha": pr.get("merge_commit_sha"),
                 "head_sha": pr.get("head_sha")} for pr in prs],
        "declarations": declarations,
        "host": {"runs": host_runs},
        "shared_state": {"restore": {"ok": bool(restore.get("ok")),
                                     "detail": restore.get("detail")}},
        "history": spec.get("history") or {},
        "waivers": spec.get("waivers") or {},
    }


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


def load_run(path, arm: str) -> Dict[str, Any]:
    """One arm's run report: every field required, a missing one is a refusal."""
    data = _load(path, "run_%s" % arm)
    if not isinstance(data, dict):
        raise AbRefused("run_invalid", "%s is not an object" % arm)
    for key in ("run_id", "sha", "tree_sha", "manifest_sha256", "status",
                "tests", "outputs"):
        if key not in data:
            raise AbRefused("run_incomplete", "%s has no %s" % (arm, key))
    if not _sha(data["sha"]) or not _sha(data["tree_sha"]):
        raise AbRefused("run_invalid", "%s names no commit or tree" % arm)
    if not HEX.match(str(data["manifest_sha256"])):
        raise AbRefused("run_invalid", "%s names no manifest hash" % arm)
    if data["status"] not in ("complete", "incomplete", "failed"):
        raise AbRefused("run_invalid", "%s status %r" % (arm, data["status"]))
    if not isinstance(data["tests"], dict) or not data["tests"]:
        raise AbRefused("run_incomplete", "%s ran no test" % arm)
    for name, result in data["tests"].items():
        value = result.get("result") if isinstance(result, dict) else result
        if value not in TEST_RESULTS:
            raise AbRefused("run_invalid", "%s: %s is %r" % (arm, name, value))
    if not isinstance(data["outputs"], (str, dict)):
        raise AbRefused("run_invalid", "%s names no output folder" % arm)
    return data


def files_of(folder) -> Dict[str, str]:
    """Every file under a folder, by relative path, with its sha256."""
    out = {}
    base = Path(folder)
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_file():
            out[path.relative_to(base).as_posix()] = _sha256_file(path)
    return out


def compare_arms(x: Dict[str, Any], y: Dict[str, Any]) -> Dict[str, str]:
    """{item: same|changed|missing|added} over tests, every test-dir file, outputs."""
    out: Dict[str, str] = {}

    def pair(one, two, key, prefix=""):
        left, right = one.get(key) or {}, two.get(key) or {}
        for name in set(left) | set(right):
            item = prefix + name
            if name not in right:
                out[item] = "missing"
            elif name not in left:
                out[item] = "added"
            elif left[name] != right[name]:
                out[item] = "changed"

    pair(x, y, "tests")
    pair(x, y, "files", "")          # every file under a tests folder
    pair(x, y, "outputs")            # the manifest's output paths
    return out


# R5, the one table: (what happened, what was declared) -> item, and the effect.
# The repeat row is read before every declaration row, so it is first here.
R5_ROWS = (
    ("differs_between_a_and_repeat", (), "not_measured", "NOT_MEASURED"),
    ("fail_in_b", (), "changed", "FAIL"),
    ("declared_but_absent", (), None, "FAIL"),
    ("not_declared", (), None, "FAIL"),
    ("renamed", ("renamed",), "changed", "ok"),
    ("dropped", ("dropped",), "changed", "ok"),
    ("changed", ("changed",), "changed", "ok"),
    ("new_skip", ("newly_skipped",), "changed", "ok"),
    ("added", ("added",), "added", "ok"),
    ("skipped_to_pass", ("changed",), "changed", "ok"),
    ("output_changed", ("changed",), "changed", "ok"),
    ("output_added", ("added",), "added", "ok"),
    ("output_dropped", ("dropped",), "changed", "ok"),
)


def _declared_for(name: str, declarations) -> Dict[str, str]:
    """The kinds declared for this item, by id and by its file."""
    kinds: Dict[str, str] = {}
    for row in declarations:
        test = row.get("test") or ""
        if test in (name, name.split("::", 1)[0]):
            kinds[row["kind"]] = row["kind"]
        elif "::" not in name and test.startswith(name + "::"):
            kinds[row["kind"]] = row["kind"]          # a file, declared by its ids
        if isinstance(row.get("from"), str) and row["from"] in (name, test):
            kinds["renamed"] = "renamed"
    return kinds


def judge_item(name: str, state: str, run_a, run_b,
               declarations) -> Tuple[Optional[str], str]:
    """(ledger item, effect) for one item, from R5 and this item's declarations."""
    kinds = _declared_for(name, declarations)
    was = (run_a.get("tests") or {}).get(name)
    now = (run_b.get("tests") or {}).get(name)
    if now in ("fail", "error"):
        return "changed", "FAIL"          # nothing covers a failing test
    if was == "pass" and now == "skipped" and "newly_skipped" not in kinds:
        return "changed", "FAIL"          # `changed` does not cover a new skip
    if state == "added" and name in (run_b.get("tests") or {}) and \
            run_b["tests"][name] in ("fail", "error"):
        return "changed", "FAIL"
    if state == "added":
        result = run_b["tests"].get(name)
        if result in ("fail", "error"):
            return "changed", "FAIL"
        if result == "skipped" and "newly_skipped" not in kinds:
            return "changed", "FAIL"
        return "added", "ok" if "added" in kinds else "FAIL"
    if state == "missing":
        return "changed", "ok" if "dropped" in kinds else "FAIL"
    if state == "changed":
        if not kinds:
            return "changed", "FAIL"
        if "changed" in kinds or "renamed" in kinds:
            return "changed", "ok"
        if "newly_skipped" in kinds:
            return "changed", "ok"
        return "changed", "FAIL"
    return None, "ok"


def plant(arm: Dict[str, Any], output_paths, work: Path) -> Tuple[bool, List[str]]:
    """One real copy of A's outputs; each path changed in turn, compare_arms must name it."""
    folder = arm.get("folder")
    paths = sorted(output_paths)
    if not folder or not Path(folder).is_dir() or not paths:
        return False, paths or ["(no path)"]
    copy = work / "planted"
    shutil.copytree(folder, copy)
    untried = []
    for rel in paths:
        target = copy / Path(rel).relative_to(Path(rel).parts[0]) \
            if False else copy / rel
        if not target.is_file():
            untried.append(rel)
            continue
        original = target.read_bytes()
        try:
            target.write_bytes(original + bytes([10]) + b"planted" + bytes([10]))
            seen = compare_arms({"outputs": arm.get("outputs") or {}},
                                {"outputs": files_of(copy)})
            if sorted(seen) != [rel]:
                untried.append(rel)
        except OSError:
            untried.append(rel)
        finally:
            target.write_bytes(original)
    return (not untried), untried


def host_attempts(record) -> List[Dict[str, Any]]:
    """Every run_attempt of every counted workflow on the frozen head (R3)."""
    head = (record.get("git") or {}).get("frozen_head")
    counted = set((record.get("manifest") or {}).get("workflows") or [])
    out = []
    for run in (record.get("host") or {}).get("runs") or []:
        if not isinstance(run, dict) or run.get("head_sha") != head:
            continue
        if counted and run.get("name") and run["name"] not in counted:
            continue
        attempts = run.get("attempts")
        last = int(run.get("run_attempt") or 1)
        if last > 1 and not isinstance(attempts, list):
            raise AbRefused("attempt_data_missing",
                            "run %s is at attempt %d; the saved data of the "
                            "earlier attempts is missing"
                            % (run.get("run_id") or run.get("id"), last))
        saved = {int(one["attempt"]): one for one in attempts or []}
        for number in range(1, last + 1):
            one = dict(run)
            one.update(saved.get(number) or {})
            one["run_id"] = str(run.get("run_id") or run.get("id") or "")
            one["attempt"] = number
            out.append(one)
    return out


def attempt_state(one: Dict[str, Any]) -> str:
    """success / failed / lost / unfinished, from the host's own facts."""
    conclusion = one.get("conclusion")
    step = bool(one.get("completed_test_step"))
    if conclusion == "success" and step:
        return "success"
    if conclusion == "failure" and step:
        return "failed"
    if conclusion in ("cancelled", "timed_out", "startup_failure") or conclusion is None:
        return "lost" if True else "lost"
    if conclusion == "failure" and not step:
        return "lost"
    return "unfinished"


def _arm(record, name: str) -> Dict[str, Any]:
    run = (record.get("runs") or {}).get(name) or {}
    folder = run.get("folder") or ""
    outputs = dict(run.get("outputs") or {})
    return {"run": run, "tests": {k: (v.get("result") if isinstance(v, dict)
                                      else v) for k, v in (run.get("tests") or {}).items()},
            "files": run.get("files") or {}, "outputs": outputs,
            "folder": folder}


def compare(record_source, waivers: Optional[Dict[str, str]] = None) -> Result:
    record = record_source if isinstance(record_source, dict) else _load(
        record_source, "record")
    result = Result(record=record, verdict=NOT_MEASURED)
    result.waived = dict(waivers or record.get("waivers") or {})
    if not all(_nonempty(source) for source in result.waived.values()):
        result.problems.append("a waiver carries no owner source id")
        result.reason = "invalid_waiver"
        return result
    # R1: the record is the spec's own collect, key by key; the first difference
    # that is not the clock is the refusal.
    spec = record.get("spec")
    if not isinstance(spec, dict):
        result.problems.append("the record carries no spec")
        result.reason = "record_disagrees"
        return result
    try:
        again = collect(spec)
    except AbRefused as exc:
        result.problems.append("%s: %s" % (exc.code, exc.detail))
        result.reason = "record_disagrees"
        return result
    left = dict(again.get("provenance") or {})
    right = dict(record.get("provenance") or {})
    left.pop("collected_at", None)
    right.pop("collected_at", None)
    if left != right:
        result.problems.append("record differs from its own collect at "
                               "`provenance`")
        result.reason = "record_disagrees"
        return result
    for key in sorted(set(again) | set(record)):
        if key in ("provenance",):
            continue
        if again.get(key) != record.get(key):
            result.problems.append("record differs from its own collect at `%s`"
                                   % key)
            result.reason = "record_disagrees"
            return result
    runs = record.get("runs") or {}
    for name in ("reference", "repeat", "candidate"):
        run = runs.get(name) or {}
        for key in ("run_id", "sha", "tree_sha", "manifest_sha256", "status",
                    "tests", "outputs"):
            if key not in run:
                result.problems.append("runs.%s has no %s" % (name, key))
    if result.problems:
        result.reason = "run_incomplete"
        return result
    if runs["candidate"].get("status") != "complete":
        result.problems.append("the candidate run is %r"
                               % runs["candidate"].get("status"))
        result.reason = "candidate_not_complete"
        return result
    attempts = host_attempts(record)
    states = [attempt_state(one) for one in attempts]
    # R3: each counted workflow is judged on its own, and both need a success
    by_workflow: Dict[str, List[str]] = {}
    for one, state in zip(attempts, states):
        by_workflow.setdefault(str(one.get("name") or ""), []).append(state)
    if by_workflow and any("success" not in group for group in by_workflow.values()):
        if any("failed" in group for group in by_workflow.values()):
            pass                                   # the failure rows decide below
        else:
            result.verdict = INCOMPLETE
            result.reason = "runner_lost"
            result.notes.append("no success on: " + ", ".join(
                sorted(name or "(unnamed)" for name, group in by_workflow.items()
                       if "success" not in group)))
            return result
    lost = [one for one, state in zip(attempts, states) if state == "lost"]
    failed = [one for one, state in zip(attempts, states) if state == "failed"]
    if len(lost) > MAX_LOST_ATTEMPTS:
        result.problems.append("%d lost runs, the plan allows %d"
                               % (len(lost), MAX_LOST_ATTEMPTS))
        result.reason = "attempts_exhausted"
        return result
    if failed and any(state == "success" for state in states):
        result.verdict = FAIL
        result.reason = "same_tree_flip"
        return result
    if failed:
        result.verdict = FAIL
        result.reason = "b_failed"
        return result
    first = next((one for one, state in zip(attempts, states) if state == "success"),
                 None)
    if first is None:
        result.verdict = INCOMPLETE
        result.reason = "runner_lost"
        return result
    named = runs["candidate"].get("run_id")
    if str(first.get("run_id") or first.get("id")) != str(named):
        result.notes.append("the candidate report names run %s; the first complete "
                            "run on that head is %s"
                            % (named, first.get("run_id") or first.get("id")))
        result.verdict = NOT_MEASURED
        result.reason = "candidate_not_first"
        return result

    a, r, b = (_arm(record, "reference"), _arm(record, "repeat"),
               _arm(record, "candidate"))
    if a["run"]["tree_sha"] != r["run"]["tree_sha"]:
        result.problems.append("the repeat ran on another tree")
        result.reason = "repeat_elsewhere"
        return result

    # the repeat row is read before every declaration row
    repeats = compare_arms(a, r)
    changed = compare_arms(a, b)
    result.items = dict(changed)
    for name in repeats:
        result.items[name] = NOT_MEASURED_ITEM

    declarations = []
    for row in record.get("declarations") or []:
        for entry in row.get("entries") or []:
            entry = dict(entry)
            entry["pr"] = row.get("pr")
            entry["registered"] = row.get("registered")
            declarations.append(entry)
    late = [row for row in declarations if row.get("registered") == "late"]
    early = [row for row in declarations if row.get("registered") != "late"]
    result.declared = [dict(row) for row in early]   # what the store may rely on

    undeclared, missing_declared = [], []
    for name, state in sorted(changed.items()):
        if name in repeats:
            continue
        item, effect = judge_item(name, state, a, b, early)
        if item:
            result.items[name] = item
        if effect == "FAIL":
            undeclared.append(name)
    outputs = set((record.get("manifest") or {}).get("outputs") or [])
    for row in early:
        name = row["test"]
        space = ("::" in name or "/tests/" in name or name in outputs)
        if not space:
            result.notes.append("the declaration of `%s` names no item: outside "
                                "the tests folders and the manifest's outputs" % name)
            continue
        present = name in changed or name in (b["tests"] or {}) or \
            name in (b["files"] or {}) or name in (b["outputs"] or {})
        if not present:
            missing_declared.append(name)
    for row in late:
        for name in (row["test"], row["test"].split("::", 1)[0]):
            if name in result.items:
                result.items[name] = NOT_MEASURED_ITEM
        result.notes.append("the late declaration of `%s` leaves it not measured; "
                            "waive it by this name" % row["test"])

    waivable = set(undeclared) | {name for name, item in result.items.items()
                                  if item in (NOT_MEASURED_ITEM, MISSING)}
    for item in sorted(result.waived):
        if item not in waivable:
            result.problems.append("waiver for `%s`, which is not a not-measured, "
                                   "missing or undeclared item" % item)
    if result.problems:
        result.verdict = NOT_MEASURED
        result.reason = "invalid_waiver"
        return result
    failing = {name for name, value in (b["tests"] or {}).items()
               if value in ("fail", "error")}
    result.undeclared = sorted(name for name in undeclared
                               if name not in result.waived or name in failing)
    result.missing_declared = sorted(set(missing_declared))

    work = Path(tempfile.mkdtemp(prefix="s11-plant-"))
    try:
        manifest_paths = list((record.get("manifest") or {}).get("outputs") or [])
        in_a = [one for one in manifest_paths
                if a["folder"] and (Path(a["folder"]) / one).is_file()]
        found, untried = plant(a, in_a, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    result.planted_checked = found
    result.planted = sorted((record.get("manifest") or {}).get("outputs") or [])
    for rel in untried:
        result.items.setdefault(rel, NOT_MEASURED_ITEM)

    if result.missing_declared:
        result.verdict = FAIL
        result.reason = "declared_change_missing"
        return result
    if result.undeclared:
        result.verdict = FAIL
        result.reason = "undeclared_change"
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
        result.reason = "noise_floor" if any(name in repeats
                                             for name in unwaived) else "not_measured"
        return result
    if changed or early:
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
        known = set(paths)
        declared = [row["test"] for row in result.declared
                    if row.get("registered") == "preregistered"
                    and row["test"] in known]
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
    put = sub.add_parser("store", help="compare a record and store the verdict")
    put.add_argument("record")
    put.add_argument("--state", required=True)
    put.add_argument("--verdict-id", required=True)
    put.add_argument("--sprint")
    put.add_argument("--waiver", action="append", default=[],
                     metavar="ITEM=SOURCE")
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
        if args.command == "store":
            import ab_store
            import ledger as ledger_module
            waivers = {}
            for item in args.waiver:
                key, sep, source = item.partition("=")
                if not sep or not key.strip() or not source.strip():
                    raise AbRefused("waiver_invalid", "--waiver needs ITEM=SOURCE")
                waivers[key.strip()] = source.strip()
            record = _load(args.record, "record")
            store_obj = ledger_module.Ledger.open(args.state)
            try:
                done = ab_store.store(record, store_obj, store_obj.connection(),
                                      args.verdict_id, sprint=args.sprint,
                                      waivers=waivers)
            finally:
                store_obj.close()
            print(json.dumps(done))
            return 0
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
