#!/usr/bin/env python3
"""The sprint A/B compare (plan 4.3 S11-inc, AB-1; step S11-inc-B).

`collect` reads one sprint's evidence and writes a record: the spec, every input
file with its sha256, and what was derived from them. `compare` calls the **same**
`collect` on that spec and refuses a record that disagrees with it (R1), then
judges on the rebuilt record: the host's runs are the attempts (R3), the pinned
check comes from its saved summary (R2), one function compares two arms (R4), one
table judges each item (R5). `store` (core/ab_store.py) runs the compare itself
and writes it in one transaction (R6).

What it takes on trust is printed in the verdict: the arms' reports, the host's
saved runs and pinned summary, the restore check, the owner's waivers. Whoever
can write those files can write the verdict; the pinned check on main and the
owner's own look are the trusted part (AB-1 R17 iii).

Python 3.10, standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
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
from ab_git import AbRefused  # noqa: E402

# The verdict and item vocabulary is core/state_schema.py's (frozen). It is
# written out here because this tool is started once per collect and once per
# compare, and importing the schema costs a fifth of a second every time;
# core/tests/test_ab_codes.py fails if these tuples drift from the schema.
PASS, FAIL, NOT_MEASURED, NO_OUTPUT_CHANGE, INCOMPLETE = (
    "PASS", "FAIL", "NOT_MEASURED", "NO OUTPUT CHANGE", "INCOMPLETE")
ITEM_RESULTS = ("same", "changed", "missing", "not_measured", "added")
SAME, CHANGED, ADDED, GONE, MISSING = "same", "changed", "added", "gone", "missing"
NOT_MEASURED_ITEM = "not_measured"
TEST_RESULTS = ("pass", "fail", "skipped", "error")
RUN_STATUSES = ("complete", "incomplete", "failed")
MAX_LOST_ATTEMPTS = 3
OWNER_FORMS = (
    re.compile(r"github:comment:[1-9][0-9]{0,19}", re.ASCII),
    re.compile(r"github:review_comment:[1-9][0-9]{0,19}", re.ASCII),
    re.compile(r"github:review:[1-9][0-9]{0,19}", re.ASCII),
    re.compile(r"bitbucket:comment:[1-9][0-9]{0,19}", re.ASCII),
    re.compile(r"jira:comment:[1-9][0-9]{0,19}", re.ASCII),
)
TRUSTED = (
    "the arms' test results: each run's own report file, hash recorded",
    "the host's saved run conclusions and whether an attempt completed a test step",
    "the pinned check's saved step summary",
    "the shared-state restore check",
    "the owner's per-item waivers, with a source id of the closed list",
)


# ---------------------------------------------------------------------------
# small readers


def _load(path, code: str, what: str) -> Any:
    file = Path(path)
    if not file.is_file():
        raise AbRefused(code, "%s: %s does not exist" % (what, file))
    try:
        return json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AbRefused(code, "%s: %s: %s" % (what, file, type(exc).__name__)) from None


def _sha256_file(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def files_under(folder) -> Dict[str, str]:
    """Every file under a folder, by relative path, with its sha256."""
    out: Dict[str, str] = {}
    base = Path(folder)
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_file():
            out[path.relative_to(base).as_posix()] = _sha256_file(path)
    return out


def _is_sha(value) -> bool:
    return isinstance(value, str) and bool(ab_git.SHA40.match(value))


def _suite_of(path: str) -> str:
    if "/tests/" in path:
        return path.rsplit("/tests/", 1)[0] + "/tests"
    if path.startswith("tests/"):
        return "tests"
    return ""


def _in_tests(path: str) -> bool:
    return path.startswith("tests/") or "/tests/" in path


def _waivers(spec) -> Dict[str, str]:
    """The spec's waivers: a list of {"item", "source_id"}, one per item."""
    rows = (spec or {}).get("waivers") or []
    if isinstance(rows, dict):
        rows = [{"item": key, "source_id": value} for key, value in rows.items()]
    if not isinstance(rows, list):
        raise AbRefused("waiver_invalid", "waivers is not a list")
    out: Dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("item"), str) \
                or not row["item"]:
            raise AbRefused("waiver_invalid", "a waiver names no item")
        if row["item"] in out:
            raise AbRefused("waiver_invalid", "two waivers for %r" % row["item"])
        out[row["item"]] = str(row.get("source_id") or "")
    return out


def _owner_source(source) -> bool:
    return isinstance(source, str) and any(form.fullmatch(source) for form in OWNER_FORMS)


# ---------------------------------------------------------------------------
# collect


def load_report(path, arm: str) -> Dict[str, Any]:
    """One arm's run report: every field required, a missing one refused by name."""
    data = _load(path, "run_incomplete", "runs.%s.report" % arm)
    if not isinstance(data, dict):
        raise AbRefused("run_incomplete", "runs.%s.report is not an object" % arm)
    for key in ("run_id", "attempt", "sha", "tree_sha", "manifest_sha256",
                "status", "tests", "outputs"):
        if key not in data:
            raise AbRefused("run_incomplete", "runs.%s.report has no %s" % (arm, key))
    if not isinstance(data["run_id"], (str, int)) or not str(data["run_id"]):
        raise AbRefused("run_invalid", "runs.%s.report names no run id" % arm)
    if not isinstance(data["attempt"], int) or data["attempt"] < 1:
        raise AbRefused("run_invalid", "runs.%s.report has no attempt number" % arm)
    if not _is_sha(data["sha"]) or not _is_sha(data["tree_sha"]):
        raise AbRefused("run_invalid", "runs.%s.report names no commit or tree" % arm)
    if not isinstance(data["manifest_sha256"], str) \
            or not ab_git.HEX.match(data["manifest_sha256"]):
        raise AbRefused("run_invalid", "runs.%s.report names no manifest hash" % arm)
    if data["status"] not in RUN_STATUSES:
        raise AbRefused("run_invalid", "runs.%s.report status %r" % (arm, data["status"]))
    if not isinstance(data["tests"], dict) or not data["tests"]:
        raise AbRefused("run_incomplete", "runs.%s.report holds no test result" % arm)
    for name, result in data["tests"].items():
        if not isinstance(name, str) or not name:
            raise AbRefused("run_invalid", "runs.%s.report has an empty test id" % arm)
        if result not in TEST_RESULTS:
            raise AbRefused("run_invalid", "runs.%s.report: %s is %r"
                            % (arm, name, result))
    if not isinstance(data["outputs"], str) or not data["outputs"]:
        raise AbRefused("run_invalid", "runs.%s.report names no outputs folder" % arm)
    return data


def _host_attempt(run: Dict[str, Any], number: int, folder: Path,
                  steps: Dict[str, str]) -> Dict[str, Any]:
    """One saved run_attempt and its jobs, as the host sent them."""
    run_id = str(run.get("id"))
    name = "%s-%d" % (run_id, number)
    saved = _load(folder / (name + ".json"), "attempt_data_missing",
                  "attempt %d of run %s" % (number, run_id))
    jobs = _load(folder / (name + "-jobs.json"), "attempt_data_missing",
                 "the jobs of attempt %d of run %s" % (number, run_id))
    if not isinstance(saved, dict) or not isinstance(jobs, dict):
        raise AbRefused("attempt_data_missing", "attempt %d of run %s" % (number, run_id))
    rows = jobs.get("jobs") if isinstance(jobs.get("jobs"), list) else []
    job = rows[0] if rows and isinstance(rows[0], dict) else {}
    workflow = str(saved.get("name") or run.get("name") or "")
    want = steps.get(workflow)
    step = None
    for entry in job.get("steps") or []:
        if isinstance(entry, dict) and entry.get("name") == want:
            step = entry
            break
    return {"run_id": run_id, "name": workflow, "attempt": number,
            "head_sha": str(saved.get("head_sha") or run.get("head_sha") or ""),
            "status": str(saved.get("status") or ""),
            "conclusion": saved.get("conclusion"),
            "started_at": str(saved.get("run_started_at") or saved.get("created_at") or ""),
            "step_status": (step or {}).get("status"),
            "step_conclusion": (step or {}).get("conclusion"),
            "has_job": bool(rows)}


def collect(spec_source) -> Dict[str, Any]:
    """The record: the spec, each named input with its sha256, and what was derived."""
    spec = spec_source if isinstance(spec_source, dict) else _load(
        spec_source, "spec_invalid", "the spec")
    if not isinstance(spec, dict):
        raise AbRefused("spec_invalid", "the spec is not an object")
    sprint = spec.get("sprint")
    if not isinstance(sprint, str) or not sprint.strip():
        raise AbRefused("spec_invalid", "spec.sprint")
    repo_path = (spec.get("repo") or {}).get("path")
    base_ref = (spec.get("repo") or {}).get("base_ref")
    head_ref = (spec.get("repo") or {}).get("head_ref")
    if not (isinstance(repo_path, str) and repo_path and isinstance(base_ref, str)
            and base_ref and isinstance(head_ref, str) and head_ref):
        raise AbRefused("spec_invalid",
                        "repo.path, repo.base_ref and repo.head_ref are required")
    admission = spec.get("admission")
    if not isinstance(admission, dict) \
            or not (admission.get("main_ref") or admission.get("main_tree_sha")):
        raise AbRefused("spec_invalid", "admission.main_ref")
    shared = spec.get("shared_state")
    if not isinstance(shared, dict) or "ok" not in shared:
        raise AbRefused("spec_invalid", "shared_state.ok")

    inputs: Dict[str, Dict[str, str]] = {}

    def named(label: str, path, code: str) -> Any:
        if not isinstance(path, str) or not path:
            raise AbRefused(code, "%s is not named" % label)
        data = _load(path, code, label)
        inputs[label] = {"path": str(path), "sha256": _sha256_file(path)}
        return data

    host_spec = spec.get("host")
    if not isinstance(host_spec, dict):
        raise AbRefused("spec_invalid", "host")
    prs = named("host.pull_requests", host_spec.get("pull_requests"),
                "spec_invalid")
    if not isinstance(prs, list):
        raise AbRefused("spec_invalid", "host.pull_requests is not a list")
    facts = ab_git.facts(repo_path, base_ref, head_ref, prs,
                         main_ref=admission.get("main_ref"),
                         main_tree_sha=admission.get("main_tree_sha"))

    runs: Dict[str, Any] = {}
    for arm, side in (("reference", "base"), ("repeat", "base"),
                      ("candidate", "head")):
        arm_spec = (spec.get("runs") or {}).get(arm)
        if not isinstance(arm_spec, dict) or not arm_spec.get("report"):
            raise AbRefused("spec_invalid", "runs.%s.report" % arm)
        path = arm_spec["report"]
        report = load_report(path, arm)
        inputs["runs.%s.report" % arm] = {"path": str(path),
                                          "sha256": _sha256_file(path)}
        wanted = facts["base_tree_sha"] if side == "base" else facts["head_tree_sha"]
        if report["tree_sha"] != wanted:
            raise AbRefused("run_elsewhere",
                            "%s ran on tree %s, git has %s"
                            % (arm, report["tree_sha"][:7], wanted[:7]))
        if report["manifest_sha256"] != facts["manifest"]["sha256"]:
            raise AbRefused("run_manifest_differs",
                            "%s was run on another manifest" % arm)
        runs[arm] = {"run_id": str(report["run_id"]),
                     "attempt": int(report["attempt"]),
                     "sha": report["sha"], "tree_sha": report["tree_sha"],
                     "manifest_sha256": report["manifest_sha256"],
                     "status": report["status"],
                     "tests": dict(report["tests"]),
                     "files": dict(facts["tests_files"][side]),
                     "outputs": files_under(report["outputs"]),
                     "folder": report["outputs"],
                     "alias_of": arm_spec.get("alias_of")}

    saved_runs = named("host.runs", host_spec.get("runs"), "host_invalid")
    if not isinstance(saved_runs, dict) or not isinstance(
            saved_runs.get("workflow_runs"), list):
        raise AbRefused("host_invalid", "host.runs holds no run list")
    listed = saved_runs["workflow_runs"]
    total = saved_runs.get("total_count")
    if isinstance(total, int) and total > len(listed):
        raise AbRefused("host_incomplete",
                        "the list holds %d runs, the host counts %d"
                        % (len(listed), total))

    manifest = facts["manifest"]
    steps = manifest["test_steps"]
    attempts: List[Dict[str, Any]] = []
    host_runs: List[Dict[str, Any]] = []
    folder = Path(str(host_spec.get("attempts") or ""))
    for run in listed:
        if not isinstance(run, dict):
            raise AbRefused("host_invalid", "a host run is not an object")
        sha = run.get("head_sha") or run.get("sha")
        if not _is_sha(sha):
            raise AbRefused("host_invalid", "a host run names no commit")
        run_id = str(run.get("id") or "")
        if not run_id:
            raise AbRefused("host_invalid", "a host run has no id")
        number = run.get("run_attempt") or 1
        if not isinstance(number, int) or number < 1:
            raise AbRefused("host_invalid", "run %s has no attempt number" % run_id)
        host_runs.append({"id": run_id, "name": str(run.get("name") or ""),
                          "head_sha": sha, "conclusion": run.get("conclusion"),
                          "status": str(run.get("status") or ""),
                          "run_attempt": number})
        if sha != facts["head_sha"] or str(run.get("name") or "") not in manifest["workflows"]:
            continue
        if not folder.is_dir():
            raise AbRefused("attempt_data_missing",
                            "no saved attempt data for run %s" % run_id)
        for one in range(1, number + 1):
            attempts.append(_host_attempt(run, one, folder, steps))
    if not all(isinstance(one.get("name"), str) for one in attempts):
        raise AbRefused("host_invalid", "an attempt names no workflow")

    pinned = host_spec.get("pinned_summary")
    if not isinstance(pinned, str) or not pinned:
        raise AbRefused("pinned_summary_missing", "host.pinned_summary")
    pinned_data = named("host.pinned_summary", pinned, "pinned_summary_invalid")
    if not isinstance(pinned_data, dict):
        raise AbRefused("pinned_summary_invalid", "the pinned summary is not an object")
    for key in ("run_id", "run_attempt", "head_sha", "conclusion", "summary"):
        if key not in pinned_data:
            raise AbRefused("pinned_summary_invalid", "the pinned summary has no %s" % key)
    if not isinstance(pinned_data["summary"], str):
        raise AbRefused("pinned_summary_invalid", "the pinned summary is not text")
    lists = ab_git.parse_summary(pinned_data["summary"])

    return {
        "schema": "bvh.ab.record/1",
        "sprint": sprint,
        "spec": spec,
        "provenance": {"collected_at": spec.get("at"), "inputs": inputs},
        "facts": {
            "git": {key: facts[key] for key in
                    ("base_sha", "base_tree_sha", "head_sha", "head_tree_sha",
                     "commits", "merges", "attribution", "derived",
                     "pinned_diff")},
            "admission": {"main_tree_sha": facts["main_tree_sha"]},
            "shared_state": {"ok": bool(shared.get("ok")),
                             "detail": shared.get("detail")},
            "manifest": manifest,
            "baseline": facts["baseline"],
            "runs": runs,
            "host": {"total_count": total if isinstance(total, int) else len(listed),
                     "runs": host_runs, "counted": attempts},
            "pinned": {"run_id": str(pinned_data["run_id"]),
                       "run_attempt": int(pinned_data["run_attempt"]),
                       "head_sha": str(pinned_data["head_sha"]),
                       "conclusion": pinned_data["conclusion"],
                       "changed": lists["changed"], "own": lists["own"]},
            "declarations": facts["declarations"],
        },
    }


# ---------------------------------------------------------------------------
# R4: one function compares two arms


def _tests_of(arm) -> Dict[str, str]:
    return {name: (value.get("result") if isinstance(value, dict) else value)
            for name, value in (arm.get("tests") or {}).items()}


def compare_arms(x: Dict[str, Any], y: Dict[str, Any],
                 outputs: Sequence[str] = (),
                 absent_missing: bool = True) -> Dict[str, str]:
    """{item: state} over test ids, every file under a tests folder, and outputs.

    States: `changed`, `added` (only in y), `gone` (only in x), `missing` (an
    output path neither arm has, which is a verdict about the sprint only when
    A and B are compared). An unchanged item is not in the answer.
    """
    out: Dict[str, str] = {}
    left, right = _tests_of(x), _tests_of(y)
    for name in set(left) | set(right):
        if name not in right:
            out[name] = GONE
        elif name not in left:
            out[name] = ADDED
        elif left[name] != right[name]:
            out[name] = CHANGED
    left, right = x.get("files") or {}, y.get("files") or {}
    for path in set(left) | set(right):
        if path not in right:
            out[path] = GONE
        elif path not in left:
            out[path] = ADDED
        elif left[path] != right[path]:
            out[path] = CHANGED
    left, right = x.get("outputs") or {}, y.get("outputs") or {}
    for path in outputs or ():
        one, two = left.get(path), right.get(path)
        if one is None and two is None:
            if absent_missing:
                out[path] = MISSING
        elif two is None:
            out[path] = GONE
        elif one is None:
            out[path] = ADDED
        elif one != two:
            out[path] = CHANGED
    return out


# ---------------------------------------------------------------------------
# R5: one table judges each item

#: (what happened, the declaration that covers it) -> ledger item, effect.
#: The repeat row is read before every declaration row, so it is not here.
R5_TABLE = (
    ("renamed either side", "renamed", "changed", "ok"),
    ("gone", "dropped", "changed", "ok"),
    ("changed", "changed", "changed", "ok"),
    ("changed from pass to skipped", "newly_skipped (by id)", "changed", "ok"),
    ("changed from skipped to pass", "changed", "changed", "ok"),
    ("added", "added", "added", "ok"),
    ("added and skipped", "added + newly_skipped (by id)", "added", "ok"),
    ("output changed", "changed", "changed", "ok"),
    ("output added", "added", "added", "ok"),
    ("output gone", "dropped", "changed", "ok"),
    ("declared but not there", "-", "-", "FAIL"),
    ("not declared", "-", "as the file", "FAIL, waivable"),
    ("a test fails or errors in B", "-", "changed", "FAIL, nothing covers it"),
    ("differs between A and its repeat", "-", "not_measured", "NOT_MEASURED"),
    ("a declaration came after its merge", "-", "not_measured", "NOT_MEASURED"),
)
FILE_KINDS = ("added", "changed", "dropped")


class Declared:
    """The effective declarations of one record, and what each names."""

    def __init__(self, facts: Dict[str, Any]):
        self.rows: List[Dict[str, Any]] = []
        self.late: List[Dict[str, Any]] = []
        for block in facts.get("declarations") or []:
            where = block.get("registered")
            for entry in block.get("entries") or []:
                row = dict(entry)
                row["registered"] = where
                (self.rows if where == "preregistered" else self.late).append(row)
        runs = facts.get("runs") or {}
        self.before = set(_tests_of(runs.get("reference") or {}))
        self.after = set(_tests_of(runs.get("candidate") or {}))

    def kinds(self, name: str) -> Tuple[set, bool]:
        """(the kinds that name this item, whether a rename moved it)."""
        is_id = "::" in name
        path = name.split("::", 1)[0] if is_id else name
        kinds, rename = set(), False
        for row in self.rows:
            if row.get("kind") == "renamed":
                old, new = row["from"], row["to"]
                if is_id:
                    method = name.split("::", 1)[1]
                    moved_to = new if "::" in new else "%s::%s" % (new, method)
                    moved_from = old if "::" in old else "%s::%s" % (old, method)
                    if name == old and moved_to in self.after:
                        rename = True
                    elif name == new and moved_from in self.before:
                        rename = True
                    elif "::" not in old and path == old and moved_to in self.after:
                        rename = True
                    elif "::" not in new and path == new and moved_from in self.before:
                        rename = True
                elif name in (old, new) and "::" not in old and "::" not in new:
                    rename = True
                continue
            test = row["test"]
            if test == name:
                kinds.add(row["kind"])
            elif is_id and test == path:
                if row["kind"] in FILE_KINDS:
                    kinds.add(row["kind"])
            elif not is_id and test.startswith(name + "::") \
                    and row["kind"] in FILE_KINDS:
                kinds.add(row["kind"])
        return kinds, rename

    def names(self) -> List[Dict[str, Any]]:
        return list(self.rows)


def judge_item(name: str, state: str, kinds: set, rename: bool,
               was, now, is_output: bool) -> Tuple[str, str]:
    """(ledger item, effect) for one item of the A-against-B compare."""
    if rename:
        return CHANGED, "ok"
    if state == MISSING:
        return MISSING, "not_measured"
    if state == ADDED:
        if not is_output and "::" in name and now == "skipped" \
                and "newly_skipped" not in kinds:
            return CHANGED, "fail"
        return ADDED, ("ok" if "added" in kinds else "fail")
    if state == GONE:
        return CHANGED, ("ok" if ("dropped" in kinds or "renamed" in kinds) else "fail")
    if is_output:
        return CHANGED, ("ok" if ("changed" in kinds or "renamed" in kinds) else "fail")
    if "::" in name:
        if was == "pass" and now == "skipped":
            return CHANGED, ("ok" if "newly_skipped" in kinds else "fail")
        return CHANGED, ("ok" if ("changed" in kinds or "renamed" in kinds) else "fail")
    return CHANGED, ("ok" if ("changed" in kinds or "renamed" in kinds) else "fail")


# ---------------------------------------------------------------------------
# the planted check and the brief


def plant(arm: Dict[str, Any], outputs: Sequence[str], work: Path) -> Tuple[bool, List[str]]:
    """One real copy of A's outputs; each path changed in turn must be named."""
    folder = Path(arm.get("folder") or "")
    paths = sorted(outputs)
    if not folder.is_dir() or not paths:
        return False, paths
    copy = work / "planted"
    shutil.copytree(folder, copy)
    untried: List[str] = []
    for rel in paths:
        target = copy / rel
        if not target.is_file():
            untried.append(rel)
            continue
        original = target.read_bytes()
        try:
            target.write_bytes(original + b"\nplanted\n")
            seen = compare_arms({"outputs": arm.get("outputs") or {}},
                                {"outputs": files_under(copy)}, paths)
            if set(seen) != {rel}:
                untried.append(rel)
        finally:
            target.write_bytes(original)
    return (not untried), untried


@dataclass
class Result:
    record: Dict[str, Any]
    verdict: str = NOT_MEASURED
    reason: str = ""
    items: Dict[str, str] = field(default_factory=dict)
    undeclared: List[str] = field(default_factory=list)
    missing_declared: List[str] = field(default_factory=list)
    declared: List[str] = field(default_factory=list)
    waived: Dict[str, str] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    planted: List[str] = field(default_factory=list)
    planted_checked: bool = False
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    compared: List[str] = field(default_factory=list)
    suggest: Dict[str, str] = field(default_factory=dict)
    trusted: Tuple[str, ...] = TRUSTED

    def brief(self) -> str:
        facts = self.record.get("facts") or {}
        git = facts.get("git") or {}
        manifest = facts.get("manifest") or {}
        runs = facts.get("runs") or {}
        lines = ["# Sprint %s A/B brief" % self.record.get("sprint"), "",
                 "| item | value |", "|---|---|",
                 "| base | `%s` (tree `%s`) |"
                 % (git.get("base_sha"), git.get("base_tree_sha")),
                 "| frozen head | `%s` (tree `%s`) |"
                 % (git.get("head_sha"), git.get("head_tree_sha")),
                 "| the counted B run | `%s` attempt %s |"
                 % ((runs.get("candidate") or {}).get("run_id"),
                    (runs.get("candidate") or {}).get("attempt")),
                 "| manifest | `%s`, read at the %s |"
                 % (manifest.get("path"), manifest.get("source")),
                 "| what decides | the pinned check on main and the owner's own "
                 "look (AB-1 R17 iii); whoever writes the report, host or summary "
                 "files writes the verdict |"]
        out = {sha: row for sha, row in (git.get("attribution") or {}).items()
               if row.get("kind") == "out_of_merge"}
        lines += ["", "## Commits outside every pull request"]
        if not out:
            lines.append("- none")
        for sha, row in sorted(out.items()):
            lines.append("- `%s` (a regeneration commit): %s"
                         % (sha, ", ".join("`%s`" % one for one in row.get("files") or [])))
        lines += ["", "## Attempts on the frozen head"]
        if not self.attempts:
            lines.append("- none")
        for one in self.attempts:
            lines.append("- run `%s` %s attempt %d: %s / %s (test step %s / %s)"
                         % (one.get("run_id"), one.get("name"), one.get("attempt"),
                            one.get("status"), one.get("conclusion"),
                            one.get("step_status"), one.get("step_conclusion")))
        others = sorted({one.get("name") for one in (facts.get("host") or {}).get("runs") or []
                         if one.get("name") not in manifest.get("workflows") and
                         one.get("head_sha") == git.get("head_sha")})
        lines += ["", "## Workflows on that head that do not count"]
        lines.append("- " + (", ".join(others) if others else "none"))
        pinned = facts.get("pinned") or {}
        lines += ["", "## Pinned check (its own saved summary)"]
        lines.append("- run `%s` attempt %s on `%s`: %s"
                     % (pinned.get("run_id"), pinned.get("run_attempt"),
                        pinned.get("head_sha"), pinned.get("conclusion")))
        for status, path in pinned.get("changed") or []:
            lines.append("- it printed: %s %s" % (status, path))
        for path in pinned.get("own") or []:
            lines.append("- a file of the pinned check itself: %s" % path)
        lines += ["", "## Declarations"]
        listed = False
        for block in facts.get("declarations") or []:
            if not block.get("entries"):
                continue
            listed = True
            for row in block["entries"]:
                if row.get("kind") == "renamed":
                    lines.append("- %s `%s` -> `%s`" % (block["registered"],
                                                       row["from"], row["to"]))
                else:
                    lines.append("- %s `%s` %s" % (block["registered"],
                                                   row["test"], row["kind"]))
        if not listed:
            lines.append("- none")
        for problem in self.problems:
            lines.append("- problem: %s" % problem)
        for note in self.notes:
            lines.append("- %s" % note)
        if self.items:
            lines += ["", "## Per-item results"]
            for path, item in sorted(self.items.items()):
                if item != SAME:
                    lines.append("- `%s`: %s" % (path, item))
        if self.waived:
            lines += ["", "## Waived items"]
            for item, source in sorted(self.waived.items()):
                lines.append("- `%s`: waived, source `%s`" % (item, source))
        if self.suggest:
            lines += ["", "## The line that would declare each of these"]
            for item, kind in sorted(self.suggest.items()):
                lines.append("  " + json.dumps({"test": item, "kind": kind}))
        lines += ["", "## What this verdict takes on trust"]
        lines += ["- %s" % one for one in self.trusted]
        lines += ["", "## Verdict", "", "%s%s"
                  % (self.verdict, " (%s)" % self.reason if self.reason else "")]
        return "\n".join(lines)

    def payload(self) -> Dict[str, Any]:
        return {"verdict": self.verdict, "reason": self.reason, "items": self.items,
                "undeclared": self.undeclared,
                "missing_declared": self.missing_declared,
                "declared": self.declared, "waived": self.waived,
                "planted": self.planted, "planted_checked": self.planted_checked,
                "problems": self.problems, "notes": self.notes,
                "trusted": list(self.trusted)}


def _stop(result: Result, verdict: str, reason: str, detail: str = "",
          names: Sequence[str] = ()) -> Result:
    result.verdict, result.reason = verdict, reason
    good = verdict in (PASS, NO_OUTPUT_CHANGE)
    if detail and not good:
        result.problems.append(detail)
    if names and not good:
        result.notes.append("%s: %s" % (reason, ", ".join(names)))
    return result


# ---------------------------------------------------------------------------
# compare


def _first_difference(record: Dict[str, Any], again: Dict[str, Any]) -> str:
    """The first key that disagree, `collected_at` apart (R1)."""
    left = dict(record.get("provenance") or {})
    right = dict(again.get("provenance") or {})
    left.pop("collected_at", None)
    right.pop("collected_at", None)
    for key in sorted(set(record) | set(again)):
        if key == "provenance":
            continue
        if record.get(key) != again.get(key):
            return "the record differs from its own collect at `%s`" % key
    if left != right:
        return "the record differs from its own collect at `provenance`"
    return ""


def _results_short(arm: str, run: Dict[str, Any], files: Dict[str, str],
                   counts: Dict[str, int], manifest: Dict[str, Any]) -> List[str]:
    """Every suite's result count is its baseline `ran`; every test file has one."""
    out: List[str] = []
    tests = _tests_of(run)
    suites = set(manifest.get("suites") or [])
    for name in sorted(tests):
        path = name.split("::", 1)[0]
        if path not in files:
            out.append("%s: `%s` is not at this arm's revision" % (arm, path))
    seen = {name.split("::", 1)[0] for name in tests}
    for path in sorted(files):
        if _suite_of(path) not in suites:
            continue
        if not (path.endswith(".py") and path.rsplit("/", 1)[-1].startswith("test_")):
            continue
        if path not in seen:
            out.append("%s: `%s` has no result in this arm" % (arm, path))
    for suite in sorted(suites):
        expected = counts.get(suite)
        if expected is None:
            out.append("%s: suite `%s` is not in the baseline at this revision"
                       % (arm, suite))
            continue
        got = sum(1 for name in tests
                  if _suite_of(name.split("::", 1)[0]) == suite)
        if got != expected:
            out.append("%s: suite `%s` has %d results, its baseline ran %d"
                       % (arm, suite, got, expected))
    return out


def _attempt_state(one: Dict[str, Any]) -> str:
    """success / failed / lost / unfinished, from the host's own facts (R3)."""
    status = one.get("status")
    conclusion = one.get("conclusion")
    step_ok = one.get("step_status") == "completed" and \
        one.get("step_conclusion") in ("success", "failure")
    if status != "completed":
        return "unfinished"
    if conclusion is None:
        return "lost"
    if conclusion == "success":
        return "success" if (one.get("step_status") == "completed"
                             and one.get("step_conclusion") == "success") else "lost"
    if conclusion == "failure":
        return "failed" if step_ok else "lost"
    return "lost"


def compare(record_source, waivers: Optional[Dict[str, str]] = None) -> Result:
    """Judge one collected record; the rebuild is the record it judges."""
    record = record_source if isinstance(record_source, dict) else _load(
        record_source, "record_invalid", "the record")
    result = Result(record=record)
    if not isinstance(record, dict) or not isinstance(record.get("spec"), dict):
        return _stop(result, NOT_MEASURED, "record_disagrees",
                     "the record carries no spec")
    try:
        again = collect(record["spec"])
    except AbRefused as exc:
        return _stop(result, NOT_MEASURED, "record_disagrees",
                     "%s: %s" % (exc.code, exc.detail))
    problem = _first_difference(record, again)
    if problem:
        return _stop(result, NOT_MEASURED, "record_disagrees", problem)
    result.record = again
    facts = again["facts"]
    git = facts["git"]
    manifest = facts["manifest"]
    runs = facts["runs"]
    result.attempts = list(facts["host"]["counted"])
    try:
        result.waived = dict(waivers if waivers is not None else _waivers(record["spec"]))
    except AbRefused as exc:
        return _stop(result, NOT_MEASURED, exc.code, exc.detail)

    # unusable input
    if (facts.get("admission") or {}).get("main_tree_sha") != git.get("base_tree_sha"):
        return _stop(result, NOT_MEASURED, "stale_a",
                     "A's tree is not main's tree at admission")
    if (facts.get("shared_state") or {}).get("ok") is not True:
        return _stop(result, NOT_MEASURED, "restore_failed",
                     "the shared state was not restored (%s)"
                     % ((facts.get("shared_state") or {}).get("detail") or "no check"))
    # the manifest and the reports
    counts = (facts.get("baseline") or {}).get(manifest.get("source")) or {}
    problems = []
    for suite in sorted(set(counts) | set(manifest.get("suites") or [])):
        if suite not in (manifest.get("suites") or []):
            problems.append("suite `%s` of the baseline is not named by the manifest"
                            % suite)
        elif suite not in counts:
            problems.append("suite `%s` of the manifest is not in the baseline" % suite)
    for workflow in manifest.get("workflows") or []:
        if not manifest["test_steps"].get(workflow):
            problems.append("workflow `%s` has no test step named" % workflow)
    if manifest.get("source") == "head":
        pinned_ran = any(one.get("name") == "Pinned check"
                         and one.get("head_sha") == git.get("head_sha")
                         for one in (facts.get("host") or {}).get("runs") or [])
        if pinned_ran and "Pinned check" not in (manifest.get("workflows") or []):
            problems.append("the pinned check ran and the new manifest does not "
                            "count it")
    if problems:
        return _stop(result, NOT_MEASURED, "manifest_incomplete", "; ".join(problems),
                     problems)
    short = []
    for arm, side in (("reference", "base"), ("repeat", "base"),
                      ("candidate", "head")):
        short += _results_short(arm, runs[arm], runs[arm]["files"],
                                (facts.get("baseline") or {}).get(side) or {}, manifest)
    if short:
        return _stop(result, NOT_MEASURED, "results_short", "; ".join(short), short)

    a, r, b = runs["reference"], runs["repeat"], runs["candidate"]
    if a["status"] != "complete" or r["status"] != "complete":
        return _stop(result, NOT_MEASURED, "reference_not_complete",
                     "A is %r and its repeat is %r" % (a["status"], r["status"]))
    if a["run_id"] == r["run_id"] and a["attempt"] == r["attempt"]:
        return _stop(result, NOT_MEASURED, "repeat_is_reference",
                     "A and its repeat are the same run")
    failing_a = {name for name, value in _tests_of(a).items()
                 if value in ("fail", "error")} | \
                {name for name, value in _tests_of(r).items()
                 if value in ("fail", "error")}
    failing_b = {name for name, value in _tests_of(b).items()
                 if value in ("fail", "error")}
    lagging = sorted(failing_a - failing_b)
    if lagging:
        return _stop(result, NOT_MEASURED, "reference_not_green",
                     "A or its repeat was red where B is green", lagging)
    if b["status"] != "complete":
        return _stop(result, NOT_MEASURED, "candidate_not_complete",
                     "the candidate run is %r" % b["status"])
    unattributed = sorted(sha for sha, row in (git.get("attribution") or {}).items()
                          if row.get("kind") == "unattributed")
    if unattributed:
        return _stop(result, NOT_MEASURED, "unattributed_commit",
                     "commits outside every pull request", unattributed)

    # what the host says
    counted = manifest.get("workflows") or []
    listed = (facts.get("host") or {}).get("runs") or []
    on_head = [one for one in listed if one.get("head_sha") == git.get("head_sha")]
    missing = [name for name in counted
               if not any(one.get("name") == name for one in on_head)]
    if missing:
        return _stop(result, INCOMPLETE, "workflow_not_run",
                     "no run of these workflows on the frozen head", missing)
    attempts = [one for one in facts["host"]["counted"]
                if one.get("name") in counted]
    states = [(_attempt_state(one), one) for one in attempts]
    by_workflow: Dict[str, List[str]] = {}
    for state, one in states:
        by_workflow.setdefault(one.get("name") or "", []).append(state)
    flips = sorted(name for name, group in by_workflow.items()
                   if "failed" in group and "success" in group)
    reds = sorted(name for name, group in by_workflow.items() if "failed" in group)
    if reds:
        if flips:
            return _stop(result, FAIL, "same_tree_flip",
                         "a success beside a failure on one head", flips)
        return _stop(result, FAIL, "b_failed",
                     "a counted run failed on the frozen head", reds)
    if any(state == "unfinished" for state, _one in states):
        return _stop(result, INCOMPLETE, "run_not_finished",
                     "a counted run has not finished")
    lost = [one for state, one in states if state == "lost"]
    if len(lost) > MAX_LOST_ATTEMPTS:
        return _stop(result, NOT_MEASURED, "attempts_exhausted",
                     "%d lost runs, more than the %d allowed"
                     % (len(lost), MAX_LOST_ATTEMPTS))
    starved = sorted(name for name, group in by_workflow.items()
                     if "success" not in group)
    if starved:
        return _stop(result, INCOMPLETE, "runner_lost",
                     "no attempt of these workflows completed", starved)
    cand_run = next((one for one in on_head if one.get("id") == b["run_id"]), None)
    if cand_run is not None:
        done = sorted((one for state, one in states
                       if state == "success" and one.get("name") == cand_run["name"]),
                      key=lambda one: (one.get("started_at") or "",
                                       one.get("run_id"), one.get("attempt")))
        if done and (done[0].get("run_id") != b["run_id"]
                     or int(done[0].get("attempt") or 0) != b["attempt"]):
            return _stop(result, NOT_MEASURED, "candidate_not_first",
                         "the candidate names run %s attempt %s; the first complete "
                         "one is run %s attempt %s"
                         % (b["run_id"], b["attempt"], done[0].get("run_id"),
                            done[0].get("attempt")))

    # the pinned check
    pinned = facts.get("pinned") or {}
    known = [one for one in on_head
             if one.get("id") == pinned.get("run_id")
             and int(one.get("run_attempt") or 1) == int(pinned.get("run_attempt") or 1)]
    if pinned.get("head_sha") != git.get("head_sha") or not known:
        return _stop(result, NOT_MEASURED, "pinned_summary_foreign",
                     "the saved summary is of another run or commit")
    ours = [[status, path] for status, path in git.get("pinned_diff") or []
            if status in ("M", "D")]
    theirs = [[status, path] for status, path in pinned.get("changed") or []]
    if sorted(ours) != sorted(theirs):
        apart = sorted({path for _status, path in ours} ^
                       {path for _status, path in theirs})
        return _stop(result, FAIL, "pinned_disagreement",
                     "the pinned check printed another list of changed tests", apart)
    if pinned.get("conclusion") != "success":
        return _stop(result, FAIL, "pinned_failed",
                     "the pinned check on main did not pass on this head")

    # the items
    outputs = list(manifest.get("outputs") or [])
    repeats = compare_arms(a, r, outputs, absent_missing=False)
    moved = compare_arms(a, b, outputs)
    declared = Declared(facts)
    for item, state in repeats.items():
        result.items[item] = NOT_MEASURED_ITEM
    if failing_b:
        result.items.update({name: CHANGED for name in failing_b})
        return _stop(result, FAIL, "item_failed",
                     "a test fails or errors in B and nothing covers it",
                     sorted(failing_b))
    missing_declared: List[str] = []
    for row in declared.names():
        if row.get("kind") == "renamed":
            for side in (row["from"], row["to"]):
                if side not in moved and not any(
                        name.startswith(side + "::") for name in moved):
                    missing_declared.append(side)
            continue
        test = row["test"]
        if test in moved or any(name.startswith(test + "::") for name in moved):
            continue
        own = "{0}::{1}".format(test.split("::", 1)[0], "") if "::" in test else ""
        if "::" in test and test.split("::", 1)[0] in moved:
            continue
        if own and own in moved:
            continue
        missing_declared.append(test)
    missing_declared = sorted(set(missing_declared))
    late: List[str] = []
    for row in declared.late:
        late.append(row.get("from") if row.get("kind") == "renamed" else row.get("test"))
        if row.get("kind") == "renamed":
            late.append(row.get("to"))
    late = [one for one in late if isinstance(one, str) and one]

    def is_late(name: str) -> bool:
        for one in late:
            if name == one or name.startswith(one + "::") or one.startswith(name + "::"):
                return True
        return False

    late_hit = set()
    undeclared: List[str] = []
    for name, state in sorted(moved.items()):
        if name in repeats:
            continue
        if is_late(name):
            result.items[name] = NOT_MEASURED_ITEM
            late_hit.add(name)
            continue
        is_output = name in outputs
        kinds, rename = declared.kinds(name)
        item, effect = judge_item(name, state, kinds, rename,
                                  _tests_of(a).get(name), _tests_of(b).get(name),
                                  is_output)
        if item not in ITEM_RESULTS:
            item = CHANGED
        result.items[name] = item
        if effect == "fail" and name not in result.waived:
            undeclared.append(name)
            result.suggest[name] = (ADDED if state == ADDED else
                                    "dropped" if state == GONE else CHANGED)
    for name in sorted(late_hit):
        result.notes.append("the late declaration of `%s` leaves it not measured; "
                            "waive it by this name, or declare it inside its own "
                            "pull request next time" % name)
    uncertain = {name for name, item in result.items.items()
                 if item in (NOT_MEASURED_ITEM, MISSING)}
    allowed = set(moved) | uncertain
    for name in sorted(result.waived):
        if not _owner_source(result.waived[name]):
            return _stop(result, NOT_MEASURED, "invalid_waiver",
                         "a waiver needs an owner source id", [result.waived[name]])
        if name not in allowed:
            return _stop(result, NOT_MEASURED, "invalid_waiver",
                         "a waiver for an item that did not move", [name])
    result.declared = sorted(name for name in moved
                             if declared.kinds(name)[0] or declared.kinds(name)[1])
    result.undeclared = sorted(undeclared)
    result.missing_declared = missing_declared

    work = Path(tempfile.mkdtemp(prefix="s11-plant-"))
    try:
        found, untried = plant(a, outputs, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    result.planted_checked = found
    result.planted = sorted(outputs)

    if missing_declared:
        return _stop(result, FAIL, "declared_change_missing",
                     "a declaration names a change that is not there", missing_declared)
    if undeclared:
        return _stop(result, FAIL, "undeclared_change",
                     "an item moved and no declaration names it", undeclared)
    unwaived = sorted(name for name, item in result.items.items()
                      if item in (NOT_MEASURED_ITEM, MISSING)
                      and name not in result.waived)
    if unwaived:
        quiet = any(name in repeats for name in unwaived)
        if quiet:
            return _stop(result, NOT_MEASURED, "noise_floor",
                         "an item differs between A and its repeat and no waiver "
                         "covers it", unwaived)
        return _stop(result, NOT_MEASURED, "not_measured",
                     "an item is not measured and no waiver covers it", unwaived)
    result.compared = sorted(set(_tests_of(a)) | set(_tests_of(b))
                             | set(a.get("files") or {}) | set(b.get("files") or {})
                             | set(outputs))
    if moved:
        return _stop(result, PASS, "declared_changes_present",
                     "the sprint's changes are declared and measured")
    return _stop(result, NO_OUTPUT_CHANGE, "no_output_change_or_none_declared",
                 "nothing the compare looks at changed")


def main(argv=None) -> int:
    """The command line lives in core/ab_cli.py; this keeps the entry point here."""
    import ab_cli
    return ab_cli.main(argv)


if __name__ == "__main__":
    sys.exit(main())
