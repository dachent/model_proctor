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
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import ab_git  # noqa: E402
from ab_files import (_load, files_under, outputs_folder, plant,  # noqa: E402
                      record_path, restore_state, restored_record, sha256_file,
                      take_state)
from ab_host import attempt_state, results_short  # noqa: E402
import ab_table  # noqa: E402
import quarantine  # noqa: E402
import replay_suite  # noqa: E402
from ab_git import AbRefused  # noqa: E402
from ab_table import (ADDED, CHANGED, GONE, ITEM_RESULTS, MISSING,
                      NOT_MEASURED_ITEM, SAME, Declared, happening, judge_item,
                      results_of)

# The verdict and item vocabulary is core/state_schema.py's (frozen). It is
# written out here because this tool is started once per collect and once per
# compare, and importing the schema costs a fifth of a second every time;
# core/tests/test_ab_codes.py fails if these tuples drift from the schema.
PASS, FAIL, NOT_MEASURED, NO_OUTPUT_CHANGE, INCOMPLETE = (
    "PASS", "FAIL", "NOT_MEASURED", "NO OUTPUT CHANGE", "INCOMPLETE")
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


def _is_sha(value) -> bool:
    return isinstance(value, str) and bool(ab_git.SHA40.match(value))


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


def answer_sha(data) -> str:
    """The commit a saved host answer names: branches/main or git/ref/heads/main.

    GitHub answers `GET /branches/main` with `commit.sha` and `GET /git/ref/...`
    with `object.sha`; anything else names no commit and is refused by the caller.
    """
    if not isinstance(data, dict):
        return ""
    for key, inside in (("commit", "sha"), ("object", "sha")):
        found = data.get(key)
        if isinstance(found, dict) and isinstance(found.get(inside), str) \
                and ab_git.SHA40.match(found[inside]):
            return found[inside]
    return ""


# ---------------------------------------------------------------------------
# collect


def _shared_restored(shared: Dict[str, Any], runs=None) -> Dict[str, Any]:
    """The restore of AB-1#9, read from the two acts' own records.

    `ab_spec --stage before_a` takes the state and writes what was taken beside
    the run record (`ab_files.record_path`: the folder of the reference arm's
    report), never only inside the snapshot; `--stage before_b` sets the used
    folder aside whole and copies the snapshot into a new one, and writes the
    restore's record beside the same place. A spec that claims a restore, a
    snapshot whose bytes no longer match the take's record, or a restore that put
    back something else is not restored (S4-O15 B-4).
    """
    path = shared.get("path")
    snapshot = shared.get("snapshot")
    if not (isinstance(path, str) and path
            and isinstance(snapshot, str) and snapshot):
        return {"ok": False,
                "detail": "no shared state named (path, snapshot); a claim is no "
                          "restore"}
    try:
        record = record_path(shared, runs)
        answer = restored_record(snapshot, path, record)
    except AbRefused as exc:
        return {"ok": False, "detail": "%s: %s" % (exc.code, exc.detail)}
    return {"ok": True,
            "detail": "%d file(s) restored from the snapshot; the used folder is "
                      "kept at %s" % (len(answer["files"]), answer.get("kept") or "")}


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
    """One saved run_attempt and all its jobs, checked against the host's list."""
    run_id = str(run.get("id"))
    label = "%s-%d" % (run_id, number)
    saved = _load(folder / (label + ".json"), "attempt_data_missing",
                  "attempt %d of run %s" % (number, run_id))
    jobs = _load(folder / (label + "-jobs.json"), "attempt_data_missing",
                 "the jobs of attempt %d of run %s" % (number, run_id))
    if not isinstance(saved, dict) or not isinstance(jobs, dict):
        raise AbRefused("attempt_data_missing", "attempt %d of run %s" % (number, run_id))
    workflow = str(run.get("name") or "")
    if str(saved.get("id")) != run_id \
            or int(saved.get("run_attempt") or 0) != number \
            or str(saved.get("name") or "") != workflow \
            or str(saved.get("head_sha") or "") != str(run.get("head_sha") or ""):
        raise AbRefused("attempt_disagrees",
                        "the saved attempt %s does not agree with the host's list"
                        % label)
    newest = number == int(run.get("run_attempt") or 1)
    if newest and (str(saved.get("status") or "") != str(run.get("status") or "")
                   or saved.get("conclusion") != run.get("conclusion")):
        raise AbRefused("attempt_disagrees",
                        "the newest saved attempt %s disagrees with the list" % label)
    rows = jobs.get("jobs") if isinstance(jobs.get("jobs"), list) else []
    found = []
    for job in rows:
        if not isinstance(job, dict):
            continue
        for entry in job.get("steps") or []:
            if isinstance(entry, dict) and entry.get("name") == steps.get(workflow):
                found.append(entry)
    red = any(one.get("conclusion") == "failure" for one in found)
    green = any(one.get("status") == "completed" and one.get("conclusion") == "success"
                for one in found)
    if red:
        step_status, step_conclusion = "completed", "failure"
    elif green:
        step_status, step_conclusion = "completed", "success"
    else:
        first = found[0] if found else {}
        step_status, step_conclusion = first.get("status"), first.get("conclusion")
    return {"run_id": run_id, "name": workflow, "attempt": number,
            "head_sha": str(saved.get("head_sha") or ""),
            "status": str(saved.get("status") or ""),
            "conclusion": saved.get("conclusion"),
            "started_at": str(saved.get("run_started_at") or saved.get("created_at") or ""),
            "step_status": step_status, "step_conclusion": step_conclusion,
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
    if not isinstance(shared, dict):
        raise AbRefused("spec_invalid", "shared_state")

    inputs: Dict[str, Dict[str, str]] = {}

    def named(label: str, path, code: str) -> Any:
        if not isinstance(path, str) or not path:
            raise AbRefused(code, "%s is not named" % label)
        data = _load(path, code, label)
        inputs[label] = {"path": str(path), "sha256": sha256_file(path)}
        return data

    host_spec = spec.get("host")
    if not isinstance(host_spec, dict):
        raise AbRefused("spec_invalid", "host")
    # the admission's own answer about main: the saved API answer says which
    # commit main is, and its sha must be the main_ref the spec admits (point C).
    source_sha = None
    source_path = admission.get("main_source")
    if source_path:
        if not isinstance(source_path, str):
            raise AbRefused("spec_invalid", "admission.main_source")
        source_sha = answer_sha(named("admission.main_source", source_path,
                                      "spec_invalid"))
        if not source_sha:
            raise AbRefused("spec_invalid",
                            "admission.main_source names no commit sha")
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
                                          "sha256": sha256_file(path)}
        wanted = facts["base_tree_sha"] if side == "base" else facts["head_tree_sha"]
        if report["tree_sha"] != wanted:
            raise AbRefused("run_elsewhere",
                            "%s ran on tree %s, git has %s"
                            % (arm, report["tree_sha"][:7], wanted[:7]))
        if report["manifest_sha256"] != facts["manifest"]["sha256"]:
            raise AbRefused("run_manifest_differs",
                            "%s was run on another manifest" % arm)
        # 72: the report names the folder as the machine that ran it saw it; a
        # downloaded artifact holds that folder beside the report. When the
        # name is already here the report's own spelling is kept, so a record
        # collected before this change still agrees with its own collect (76).
        folder = outputs_folder(report["outputs"], path)
        runs[arm] = {"run_id": str(report["run_id"]),
                     "attempt": int(report["attempt"]),
                     "sha": report["sha"], "tree_sha": report["tree_sha"],
                     "manifest_sha256": report["manifest_sha256"],
                     "status": report["status"],
                     "tests": dict(report["tests"]),
                     "files": dict(facts["tests_files"][side]),
                     "outputs": files_under(folder),
                     "folder": (report["outputs"]
                                if Path(report["outputs"]) == folder
                                else str(folder)),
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
                     "base_contained", "commits", "merges", "attribution", "derived",
                     "pinned_diff", "ids", "line")},
            "admission": {"main_tree_sha": facts["main_tree_sha"],
                          "main_ref": facts.get("main_ref"),
                          "main_source": source_sha},
            "shared_state": _shared_restored(shared, spec.get("runs")),
            "manifest": manifest,
            "baseline": facts["baseline"],
            "test_files": facts["test_files"],
            "runs": runs,
            "host": {"total_count": total if isinstance(total, int) else len(listed),
                     "runs": host_runs, "counted": attempts},
            "pinned": {"run_id": str(pinned_data["run_id"]),
                       "run_attempt": int(pinned_data["run_attempt"]),
                       "head_sha": str(pinned_data["head_sha"]),
                       "conclusion": pinned_data["conclusion"],
                       "changed": lists["changed"], "own": lists["own"]},
            "declarations": facts["declarations"],
            "steps": facts["steps"],
        },
    }


# ---------------------------------------------------------------------------
# R4: one function compares two arms


def compare_arms(x: Dict[str, Any], y: Dict[str, Any],
                 outputs: Sequence[str] = (),
                 absent_missing: bool = True) -> Dict[str, str]:
    """{item: state} over test ids, every file under a tests folder, and outputs.

    States: `changed`, `added` (only in y), `gone` (only in x), `missing` (an
    output path neither arm has, which is a verdict about the sprint only when
    A and B are compared). An unchanged item is not in the answer.
    """
    out: Dict[str, str] = {}
    left, right = results_of(x), results_of(y)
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
# the verdict object (R5, the table as data, is core/ab_table.py)


class Result:
    """One verdict: what compare decided and the brief's own notes."""

    def __init__(self, record: Dict[str, Any]):
        self.record = record
        self.verdict: str = NOT_MEASURED
        self.reason: str = ""
        self.items: Dict[str, str] = {}
        self.undeclared: List[str] = []
        self.missing_declared: List[str] = []
        self.declared: List[str] = []
        self.waived: Dict[str, str] = {}
        self.notes: List[str] = []
        self.problems: List[str] = []
        self.planted: List[str] = []
        self.planted_checked: bool = False
        self.attempts: List[Dict[str, Any]] = []
        self.compared: List[str] = []
        self.suggest: Dict[str, str] = {}
        self.trusted: Tuple[str, ...] = TRUSTED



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


def _declared_added(path: str, declared) -> bool:
    """Is this output path the subject of a preregistered `added` row?"""
    for row in declared.names():
        if row.get("kind") == "added" and row.get("test") == path:
            return True
    return False


def _serial_entries():
    """The reviewed serial list, or nothing (a broken list quarantines by rule)."""
    path = Path(_HERE).parent / quarantine.SERIAL_PATH
    try:
        return quarantine.load_serial(path)
    except Exception:                                    # noqa: BLE001
        return []


def _serial_alone(path=None, repo=None, head=None, list_path=None):
    """The serial job's record, from the artifact its job named, or `{}`.

    CI writes it (`core/serial_run.py`) outside the checkout and names it in
    `BVH_SERIAL_RUN`; the A/B gate reads the same record the bar's CLI reads, so
    a serial entry's flip is decided by the run the plan asks for instead of
    staying undecided. The record is bound to the head and the list being
    judged, and a record git tracks at that commit is refused -- an empty answer
    here leaves the flip **open**, which quarantines the gate: a forged or
    broken record is never a pass. The CLI refuses each by name.
    """
    if path is None:
        path = quarantine.alone_path(repo)
    if path is None:
        return {}
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        return quarantine.load_alone(path, repo=repo, head=head,
                                     list_path=list_path)
    except Exception:                                    # noqa: BLE001 - empty
        return {}


def _same_tree_flips(a: Dict[str, Any], r: Dict[str, Any], tree,
                     waived=None, alone_runs=None,
                     serial_entries=None) -> Tuple[List[str], List[str]]:
    """(covered, open): the tests CTL-5 sees red in A and green in A's repeat.

    Covered is a serial entry whose own alone-run decided it, or an accepted
    waiver; open is everything else, and an open flip quarantines the gate. The
    alone-run is the CI leg's for that test (`alone_runs`, read from its own
    artifact when not given and bound to this run's head and list), so a tested
    entry is decided by the run alone.
    """
    first = results_of(a)
    again = results_of(r)
    entries = _serial_entries() if serial_entries is None else serial_entries
    if alone_runs is None:
        repo = Path(_HERE).parent
        list_path = repo / quarantine.SERIAL_PATH
        alone_runs = _serial_alone(
            repo=repo, head=str(r.get("sha") or ""),
            list_path=list_path if list_path.is_file() else None)
    waived = waived or {}
    covered, open_flips = [], []
    for name in sorted(first):
        if first[name] not in ("fail", "error"):
            continue
        if again.get(name) not in ("pass", "skipped"):
            continue
        alone = (alone_runs or {}).get(name)
        verdict = quarantine.decide(
            name,
            {"run_id": str(a.get("run_id")), "sha": str(a.get("sha")),
             "tree": str(tree or ""), "outcome": "failed"},
            {"run_id": str(r.get("run_id")), "sha": str(r.get("sha")),
             "tree": str(tree or ""), "outcome": "passed"},
            alone=alone if isinstance(alone, dict) else None,
            serial_entries=entries)
        if verdict["action"] == "allow" or name in waived:
            covered.append(name)
        else:
            open_flips.append(name)
    return covered, open_flips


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
    if git.get("base_contained") is not True:
        return _stop(result, NOT_MEASURED, "base_not_contained",
                     "the base is not an ancestor of the frozen head (AB-1 R17 ii)")
    admission = facts.get("admission") or {}
    if admission.get("main_source") and admission.get("main_source") != admission.get("main_ref"):
        return _stop(result, NOT_MEASURED, "stale_a",
                     "the host's saved answer says main is %s; the spec's main_ref "
                     "is %s" % (admission.get("main_source"),
                                admission.get("main_ref")))
    if admission.get("main_tree_sha") != git.get("base_tree_sha"):
        return _stop(result, NOT_MEASURED, "stale_a",
                     "A's tree is not main's tree at admission")
    if (facts.get("shared_state") or {}).get("ok") is not True:
        return _stop(result, NOT_MEASURED, "restore_failed",
                     "the shared state was not restored (%s)"
                     % ((facts.get("shared_state") or {}).get("detail") or "no check"))
    # the manifest and the reports: a suite the head's baseline counts must be
    # named by the manifest read, in the sprint that causes the difference; a
    # manifest suite the head's baseline no longer has is a retired suite (G1)
    counts = (facts.get("baseline") or {}).get("head") or {}
    problems = []
    named = manifest.get("head_suites") or manifest.get("suites") or []
    for suite in sorted(counts):
        if suite not in named:
            problems.append("suite `%s` of the baseline is not named by the manifest"
                            % suite)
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
        short += results_short(arm, runs[arm], runs[arm]["files"],
                                (facts.get("baseline") or {}).get(side) or {},
                                manifest, (facts.get("test_files") or {}).get(side) or [])
    if short:
        return _stop(result, NOT_MEASURED, "results_short", "; ".join(short), short)

    a, r, b = runs["reference"], runs["repeat"], runs["candidate"]
    if a["status"] != "complete" or r["status"] != "complete":
        return _stop(result, NOT_MEASURED, "reference_not_complete",
                     "A is %r and its repeat is %r" % (a["status"], r["status"]))
    if (a["run_id"], a["attempt"]) == (r["run_id"], r["attempt"]):
        return _stop(result, NOT_MEASURED, "repeat_is_reference",
                     "A and its repeat are the same run")
    if (b["run_id"], b["attempt"]) in ((a["run_id"], a["attempt"]),
                                       (r["run_id"], r["attempt"])):
        return _stop(result, NOT_MEASURED, "runs_not_distinct",
                     "B is one of the two A runs; three runs are three")
    if b["sha"] != git.get("head_sha"):
        return _stop(result, NOT_MEASURED, "run_elsewhere",
                     "the candidate report's sha %r is not the frozen head"
                     % (b["sha"],))
    if a.get("alias_of") and str(a["alias_of"]) != "%s#%s" % (a["run_id"], a["attempt"]):
        return _stop(result, NOT_MEASURED, "alias_mismatch",
                     "the alias %r names another run than A, which is %s#%s"
                     % (a["alias_of"], a["run_id"], a["attempt"]))
    failing_a = {name for name, value in results_of(a).items()
                 if value in ("fail", "error")} | \
                {name for name, value in results_of(r).items()
                 if value in ("fail", "error")}
    failing_b = {name for name, value in results_of(b).items()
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
        named = ["%s: %s" % (sha, (git["attribution"][sha] or {}).get("why"))
                 if (git["attribution"][sha] or {}).get("why") else sha
                 for sha in unattributed]
        return _stop(result, NOT_MEASURED, "unattributed_commit",
                     "commits outside every pull request", named)

    def early_verdict():
        """What the host and the pinned check say, or None (G4, R2)."""
        counted = manifest.get("workflows") or []
        listed = (facts.get("host") or {}).get("runs") or []
        on_head = [one for one in listed if one.get("head_sha") == git.get("head_sha")]
        missing = [name for name in counted
                   if not any(one.get("name") == name for one in on_head)]
        if missing:
            return (INCOMPLETE, "workflow_not_run",
                         "no run of these workflows on the frozen head", missing)
        attempts = [one for one in facts["host"]["counted"]
                    if one.get("name") in counted]
        states = [(attempt_state(one), one) for one in attempts]
        by_workflow: Dict[str, List[str]] = {}
        for state, one in states:
            by_workflow.setdefault(one.get("name") or "", []).append(state)
        flips = sorted(name for name, group in by_workflow.items()
                       if "failed" in group and "success" in group)
        reds = sorted(name for name, group in by_workflow.items() if "failed" in group)
        if reds:
            if flips:
                return (FAIL, "same_tree_flip",
                             "a success beside a failure on one head", flips)
            return (FAIL, "b_failed",
                         "a counted run failed on the frozen head", reds)
        if any(state == "unfinished" for state, _one in states):
            return (INCOMPLETE, "run_not_finished",
                         "a counted run has not finished")
        lost = [one for state, one in states if state == "lost"]
        if len(lost) > MAX_LOST_ATTEMPTS:
            return (NOT_MEASURED, "attempts_exhausted",
                         "%d lost runs, more than the %d allowed"
                         % (len(lost), MAX_LOST_ATTEMPTS))
        starved = sorted(name for name, group in by_workflow.items()
                         if "success" not in group)
        if starved:
            return (INCOMPLETE, "runner_lost",
                         "no attempt of these workflows completed", starved)
        named = [one for one in attempts
                 if one.get("run_id") == b["run_id"]
                 and int(one.get("attempt") or 0) == int(b["attempt"])]
        if not named:
            return (NOT_MEASURED, "candidate_not_listed",
                    "the candidate names run %s attempt %s, which is no counted "
                    "workflow's run on the frozen head"
                    % (b["run_id"], b["attempt"]))
        if named[0].get("name") == "Pinned check":
            return (NOT_MEASURED, "candidate_is_pinned",
                    "B is the pinned check, which runs only main's suites; the "
                    "candidate must be the sprint's own test run")
        cand_run = next((one for one in on_head if one.get("id") == b["run_id"]), None)
        if cand_run is not None:
            done = sorted((one for state, one in states
                           if state == "success" and one.get("name") == cand_run["name"]),
                          key=lambda one: (one.get("started_at") or "",
                                           one.get("run_id"), one.get("attempt")))
            if done and (done[0].get("run_id") != b["run_id"]
                         or int(done[0].get("attempt") or 0) != b["attempt"]):
                return (NOT_MEASURED, "candidate_not_first",
                             "the candidate names run %s attempt %s; the first complete "
                             "one is run %s attempt %s"
                             % (b["run_id"], b["attempt"], done[0].get("run_id"),
                                done[0].get("attempt")))

        # the pinned check
        pinned = facts.get("pinned") or {}
        known = [one for one in on_head
                 if one.get("id") == pinned.get("run_id")
                 and int(one.get("run_attempt") or 1) == int(pinned.get("run_attempt") or 1)]
        if pinned.get("head_sha") != git.get("head_sha") or not known \
                or known[0].get("name") != "Pinned check" \
                or known[0].get("conclusion") != pinned.get("conclusion"):
            return (NOT_MEASURED, "pinned_summary_foreign",
                         "the saved summary is not the pinned check's run on this head")
        ours = [[status, path] for status, path in git.get("pinned_diff") or []
                if status in ("M", "D")]
        # a typechange (git's T on a file that became a link) is a change of that
        # file; our own diff says M, so the two lists are compared in those words
        theirs = [[("M" if status == "T" else status), path]
                  for status, path in pinned.get("changed") or []]
        if sorted(ours) != sorted(theirs):
            apart = sorted({path for _status, path in ours} ^
                           {path for _status, path in theirs})
            return (FAIL, "pinned_disagreement",
                         "the pinned check printed another list of changed tests", apart)
        if pinned.get("conclusion") != "success":
            return (FAIL, "pinned_failed",
                         "the pinned check on main did not pass on this head")
        return None

    early = early_verdict()

    # the items
    outputs = list(manifest.get("outputs") or [])
    repeats = compare_arms(a, r, outputs, absent_missing=False)
    moved = compare_arms(a, b, outputs)
    declared = Declared(facts, moved, outputs)
    for item, state in repeats.items():
        result.items[item] = NOT_MEASURED_ITEM
    # 76/78: an output's own judgement is an item of the compare, under the name
    # the owner waives, and every copy that EXISTS in an arm is judged by
    # itself: one that is not the document it must be — half-written, a FAIL, a
    # file new in the candidate — or one the manifest lists and that cannot be
    # read, is `output:<path>`, not measured, and needs the owner's own waiver,
    # whatever the path's own item says. Only a copy missing from an arm is
    # covered by that arm's missing item.
    for path in outputs:
        if not replay_suite.is_replay_output(path):
            continue          # a plain output keeps the compare's own rule
        judged = []
        for arm in (a, r, b):
            if path not in (arm.get("outputs") or {}):
                continue      # missing here: this arm's own item is the answer
            try:
                judged.append(replay_suite.judge_output(
                    (Path(arm.get("folder") or "") / path).read_bytes()))
            except OSError:
                judged.append(replay_suite.UNUSABLE)   # listed, unreadable
        if any(one != replay_suite.GOOD for one in judged):
            result.items["output:%s" % path] = NOT_MEASURED_ITEM
    if failing_b:
        result.items.update({name: CHANGED for name in failing_b})
        return _stop(result, FAIL, "item_failed",
                     "a test fails or errors in B and nothing covers it",
                     sorted(failing_b))
    late: List[str] = []
    for row in declared.late:
        if row.get("kind") == "renamed":
            late.extend([row.get("from"), row.get("to")])
        else:
            late.append(row.get("test"))
    late = [one for one in late if isinstance(one, str) and one]

    def is_late(name: str) -> bool:
        for one in late:
            if name == one or name.startswith(one + "::") or one.startswith(name + "::"):
                return True
        return False

    # G3 (ruling 1a): a row must be true for its own step; a rename also needs one
    # `from` and one `to` in its step, not over the sprint. No row is added up.
    missing_declared = declared.false_rows()
    by_step: Dict[int, List[Dict[str, Any]]] = {}
    for row in declared.rows:
        if row.get("kind") == "renamed" and declared.true(row):
            for one in declared.step_of(row):
                by_step.setdefault(id(one), []).append(row)
    for group in by_step.values():
        froms = [row["from"] for row in group]
        tos = [row["to"] for row in group]
        for row in group:
            if froms.count(row["from"]) > 1 or tos.count(row["to"]) > 1:
                missing_declared.append(row["from"])
    missing_declared = sorted(set(missing_declared))

    before, after = results_of(a), results_of(b)
    undeclared: set = set()
    late_hit = set()

    def mark_late(name: str) -> bool:
        if not is_late(name):
            return False
        result.items[name] = NOT_MEASURED_ITEM
        late_hit.add(name)
        return True

    # G3 (ruling 1): whatever a step changed and no true row of that step covers
    # is undeclared — also when a later step undoes it; only results are net.
    for _step, items in declared.uncovered().items():
        for name in items:
            if name in repeats:
                continue
            if mark_late(name):
                continue
            undeclared.add(name)
    # B1 (n2): an id A ran and B does not must arrive at a name B ran, through
    # the true renames in step order, or a true `dropped` row must name it or its
    # file. A rename row alone never hides a test that B never ran.
    for name in sorted(before):
        if name in after or name in repeats or name in undeclared:
            continue
        if mark_late(name):
            continue
        end = declared.forward(name)
        if end in after or declared.is_dropped(end) or declared.is_dropped(name):
            continue
        if end in undeclared:
            continue          # a step's own items already name this loss
        undeclared.add(name)
    # an id no tree reader sees: the results moved it, so a true row must name it
    for name, state in sorted(moved.items()):
        if name not in declared.unseen or state not in (ADDED, GONE):
            continue
        if name in repeats or name in undeclared:
            continue
        if mark_late(name):
            continue
        if not declared.covers_unseen(name, state):
            undeclared.add(name)
    # the results are judged net: a test whose result moved, and the outputs
    for name, state in sorted(moved.items()):
        if name in repeats or name in undeclared:
            continue
        if mark_late(name):
            continue
        is_output = name in outputs
        if is_output:
            happened = happening(state, None, None, True)
        elif "::" in name:
            was, now = before.get(declared.back(name)), after.get(name)
            if state == CHANGED:
                if was == now:
                    continue
                happened = happening(state, was, now, False)
            elif state == ADDED and now == "skipped":
                if was == "skipped":
                    continue           # still skipped, another name: nothing to declare
                happened = "added_skipped"
            else:
                continue
        else:
            continue                 # a file: the step's own coverage decided it
        kinds, _rename = declared.kinds(name)
        _item, effect = judge_item(happened, kinds)
        if effect == "fail":
            undeclared.add(name)

    # the items, for the record and the brief (a renamed item is `changed`)
    for name, state in sorted(moved.items()):
        if name in repeats:
            continue
        if is_late(name):
            result.items[name] = NOT_MEASURED_ITEM
            late_hit.add(name)
            continue
        is_output = name in outputs
        kinds, rename = declared.kinds(name)
        was, now = before.get(name), after.get(name)
        other = declared.counterpart(name) if rename else ""
        edited = False
        if rename and state == ADDED and other:
            was = before.get(other)
        if rename and state not in (GONE, ADDED):
            rename = False                 # a moved file's ids of the same name
        if rename:
            if state == ADDED and "::" not in name and other:
                edited = declared.is_moved_edit(name)
            if state == GONE:
                happened = "renamed"
            elif now in ("fail", "error"):
                happened = "red_in_b"
            elif was == "pass" and now == "skipped":
                happened = "changed_to_skip"
            elif was == "skipped" and now == "pass":
                happened = "changed_from_skip"
            elif edited and "changed" not in kinds:
                happened = "moved_edited"
            else:
                happened = "renamed"
        else:
            happened = happening(state, was, now, is_output)
            if now in ("fail", "error"):
                happened = "red_in_b"
        item, _effect = judge_item(happened, kinds)
        if item not in ITEM_RESULTS:
            item = CHANGED
        result.items[name] = item
    found_undeclared = set(undeclared)
    for name in sorted(found_undeclared):
        result.items.setdefault(name, CHANGED)   # a waiver of it needs an item to name
    undeclared = {one for one in undeclared if one not in result.waived}
    for name in sorted(undeclared):
        state = moved.get(name)
        result.suggest[name] = (ADDED if state == ADDED else
                                "dropped" if state == GONE else CHANGED)
    for name in sorted(late_hit):
        result.notes.append("the late declaration of `%s` leaves it not measured; "
                            "waive it by this name, or declare it inside its own "
                            "pull request next time" % name)
    # CTL-5: a test red in A and green in its own repeat on one tree is a flip,
    # not noise. A serial entry with its own alone-run decides it, and an accepted
    # waiver covers it; anything else quarantines the gate.
    covered, open_flips = _same_tree_flips(a, r, git.get("base_tree_sha"),
                                           result.waived or {})
    for name in sorted(covered):
        result.notes.append(" flipped on one tree and is covered (a serial "
                            "entry with its alone-run, or a waiver)" % name)
    uncertain = {name for name, item in result.items.items()
                 if item in (NOT_MEASURED_ITEM, MISSING)}
    allowed = set(moved) | uncertain | found_undeclared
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
    # the mirror of a lost test, and never a FAIL: a new id that is in B's tree
    # and in no result of B is named to the owner as declared but not run
    tree_ids = ((facts.get("git") or {}).get("ids") or {}).get("head") or {}
    for name in sorted({one for rows in tree_ids.values() for one in rows} - set(after)):
        if name in before:
            continue
        result.notes.append("`%s` is declared, but not run: it is in B's tree and "
                            "in no result of B" % name)

    if not outputs:
        return _stop(result, NOT_MEASURED, "no_outputs",
                     "the manifest names no output, so nothing is planted")
    in_a = [path for path in outputs if path in (a.get("outputs") or {})]
    handled = [path for path in outputs if path not in (a.get("outputs") or {})
               and (path in result.waived or _declared_added(path, declared))]

    if missing_declared:
        return _stop(result, FAIL, "declared_change_missing",
                     "a declaration names a change that is not there", missing_declared)
    if undeclared:
        return _stop(result, FAIL, "undeclared_change",
                     "an item moved and no declaration names it", undeclared)
    unwaived = sorted(name for name, item in result.items.items()
                      if item in (NOT_MEASURED_ITEM, MISSING)
                      and name not in result.waived and name not in covered)
    if open_flips:
        return _stop(result, NOT_MEASURED, "same_tree_flip",
                     "a test went red and then green on one tree; the gate is "
                     "quarantined until the serial list carries it",
                     sorted(open_flips))
    if unwaived:
        quiet = any(name in repeats for name in unwaived)
        if quiet:
            return _stop(result, NOT_MEASURED, "noise_floor",
                         "an item differs between A and its repeat and no waiver "
                         "covers it", unwaived)
        return _stop(result, NOT_MEASURED, "not_measured",
                     "an item is not measured and no waiver covers it", unwaived)
    # G6: a report that may still be a good verdict must plant every output path A
    # has; a path added by a declaration or missing under a waiver is handled and
    # named, and a path neither planted nor handled is no verdict.
    import shutil
    import tempfile

    work = Path(tempfile.mkdtemp(prefix="s11-plant-"))
    try:
        planted, untried = plant(a, in_a, work, compare_arms)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    tried = [path for path in in_a if path not in untried]
    result.planted = sorted(tried)
    result.planted_checked = bool(planted) and not any(
        path not in tried and path not in handled for path in outputs)
    for path in sorted(handled):
        result.notes.append("`%s` is not in A and is handled: %s; it is not planted"
                            % (path, "waived" if path in result.waived
                               else "declared added"))
    if not result.planted_checked:
        return _stop(result, NOT_MEASURED, "planted_not_tried",
                     "an output path of the manifest was neither planted nor "
                     "handled", sorted(set(outputs) - set(tried) - set(handled)))
    if early:
        return _stop(result, *early)
    result.compared = sorted(set(results_of(a)) | set(results_of(b))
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
