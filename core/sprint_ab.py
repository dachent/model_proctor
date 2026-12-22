#!/usr/bin/env python3
"""The sprint A/B compare (plan 4.3 S11-inc R13/R14, AB-1).

One compare from a sprint record: the reference run A (on the tree the sprint
started from), the repeated A (the noise floor), every B attempt on the frozen
head, the ordered step PRs with their declared changes, the frozen head's
commits with their attribution, the batch record, the pinned check's own summary
and the host's run list. The rules are the ones the step row states:

* **Two directions.** A PASS needs every declared change present in B and
  nothing undeclared changed. A test of A that is gone or whose file differs,
  an added test and a changed output path are all read from the two records; a
  declaration turns a change into a line of the brief, an undeclared one into a
  FAIL.
* **The noise floor.** A test whose result differs between A and its repeat is
  NOT_MEASURED for that item -- not dropped -- and the whole verdict stays
  NOT_MEASURED unless the item carries the owner's waiver.
* **No verdict** (the row is not written at all) for a stale A, an unattributed
  commit, a lost runner with no complete attempt, a failed shared-state restore,
  or a run that carries no manifest.
* **A flip is not a pass.** A green B after a failed B on the same head is a
  same-tree flip: FAIL and the gate is quarantined (CTL-5).
* **The planted difference.** Before its verdict counts, the compare must find
  one planted difference, on a copy of A, in every output path of the
  pre-registered manifest. A path that was not tried is NOT_MEASURED.
* **R17, sprint 1.** The pinned check's summary and the host's run list stand
  beside the script's verdict; a disagreement between them is a FAIL.

The record is written through the frozen tables (`ab_runs`, `ab_verdicts`,
`ab_items`, `waivers`, opened with `state_schema.open_control`) and the ledger
event through the frozen `Ledger.append` call, which the caller supplies: P02's
implementation lands in parallel, and the tests use the bench in
`core/tests/sqlite_doubles.py`. S6 and S10 wire this; until then the CLI is the
caller.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import contract_suite
import interfaces as ifc
import state_schema as schema

NO_VERDICT = None

#: The result vocabulary of the frozen `ab_items` table.
SAME, CHANGED, MISSING, NOT_MEASURED_ITEM, ADDED = (
    "same", "changed", "missing", "not_measured", "added")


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
    items: Dict[str, str] = field(default_factory=dict)
    undeclared: List[str] = field(default_factory=list)
    missing_declared: List[str] = field(default_factory=list)
    declared: List[Dict[str, Any]] = field(default_factory=list)
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    planted_checked: bool = False
    quarantined: bool = False
    waived: Dict[str, str] = field(default_factory=dict)

    def listed_by_name(self) -> List[str]:
        return ["%s (PR #%s, %s)" % (row["test"], row["pr"], row["kind"])
                for row in self.declared]

    def brief(self) -> str:
        """The sprint brief: the record, then the verdict, side by side (R14/R17)."""
        data = self.record
        lines = ["# Sprint %s A/B brief" % data.get("sprint", "?"), ""]
        reference = data["reference"]
        lines += ["| item | value |", "|---|---|",
                  "| tree A ran on | `%s` |" % reference["tree_sha"],
                  "| `main`'s tree at admission | `%s` |"
                  % data["admission"]["main_tree_sha"],
                  "| frozen head | `%s` |" % data["candidate"]["frozen_head"],
                  "| the counted B run | `%s` |" % data["candidate"]["run_id"]]
        prs = data.get("prs", [])
        lines.append("| ordered step PRs | %s |" % (", ".join(
            "#%s `%s`" % (pr["number"], pr.get("merge_sha", "")[:7]) for pr in prs)
            or "none"))
        lines.append("")
        lines.append("## Attempts on the frozen head")
        for attempt in self.attempts or data.get("attempts", []):
            lines.append("- `%s` head `%s` tree `%s`: %s / %s"
                         % (attempt.get("run_id"), attempt.get("head", "")[:7],
                            attempt.get("tree_sha", "")[:7],
                            attempt.get("status"), attempt.get("conclusion")))
        lines.append("")
        lines.append("## Pinned check and the host's runs (R17)")
        pinned = data.get("pinned_check") or {}
        lines.append("- pinned check: %s" % (pinned.get("summary", "absent")))
        if pinned.get("changed"):
            lines.append("- pinned check, changed test files: %s"
                         % ", ".join(pinned["changed"]))
        if pinned.get("deleted"):
            lines.append("- pinned check, deleted test files: %s"
                         % ", ".join(pinned["deleted"]))
        for run in data.get("host_runs", []):
            lines.append("- host run `%s` on `%s`: %s"
                         % (run["run_id"], run["sha"][:7], run["conclusion"]))
        lines.append("")
        lines.append("## Declared changes (by name)")
        if self.declared:
            for row in self.declared:
                lines.append("- `%s` (%s, PR #%s)" % (row["test"], row["kind"],
                                                       row["pr"]))
        else:
            lines.append("- none declared")
        if self.undeclared:
            lines.append("")
            lines.append("## Undeclared changes")
            for name in self.undeclared:
                lines.append("- `%s`" % name)
        if self.missing_declared:
            lines.append("")
            lines.append("## Declared but absent from B")
            for name in self.missing_declared:
                lines.append("- `%s`" % name)
        if self.items:
            lines.append("")
            lines.append("## Per-item results")
            for path, item in sorted(self.items.items()):
                if item != SAME:
                    lines.append("- `%s`: %s" % (path, item))
        if self.waived:
            lines.append("")
            lines.append("## Waived items (per item, never carried over)")
            for item, source in sorted(self.waived.items()):
                lines.append("- `%s`: waived by the owner, source `%s`" % (item, source))
        history = data.get("history") or {}
        if history.get("last_runs_ended_well") is False:
            lines += ["", "## Named before the sprint",
                      "- the project's last runs did not end well: %s"
                      % history.get("detail", "no detail recorded")]
        for note in self.notes:
            lines.append("- %s" % note)
        lines += ["", "## Verdict", "",
                  "%s%s" % (self.verdict or "NO VERDICT",
                            " (%s)" % self.reason if self.reason else "")]
        if self.quarantined:
            lines.append("The gate is quarantined: a flip on one tree is not a pass "
                         "(CTL-5).")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Reading the record


def _require(data, key, kind=dict):
    if not isinstance(data, dict):
        raise AbRefused("record_invalid", "the record is not an object")
    value = data.get(key)
    if not isinstance(value, kind):
        raise AbRefused("record_invalid", f"{key} is not a {kind.__name__}")
    return value


def _load_record(source) -> Dict[str, Any]:
    if isinstance(source, dict):
        return source
    path = Path(source)
    if not path.is_file():
        raise AbRefused("record_missing", str(path))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AbRefused("record_unreadable", f"{path}: {type(exc).__name__}") from None


def preflight(data) -> List[Dict[str, str]]:
    """What has to be named before the sprint starts, not at admission."""
    notes = []
    history = data.get("history") or {}
    if history.get("last_runs_ended_well") is False:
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
        for kind, key in (("tests_added", "test"), ("tests_changed", "test"),
                          ("tests_removed", "test"), ("outputs", "path")):
            for name in declared.get(kind) or []:
                out.append({"pr": pr.get("number"), "kind": kind,
                            key: name, "test": name, "path": name})
    return out


def _declared_names(declared, kind):
    return {row["test"] for row in declared if row["kind"] == kind}


def _attribution(data) -> Dict[str, str]:
    """Every commit of the frozen head, and what attributes it (R15)."""
    out = {}
    batch = data.get("batch") or {}
    for pr in data.get("prs", []):
        for key in ("merge_sha", "head_sha"):
            if pr.get(key):
                out[pr[key]] = "pr:%s" % pr.get("number")
    for merge in batch.get("merges") or []:
        out[merge.get("merge_sha")] = "batch"
    derived = set(data.get("derived") or [])
    for regen in batch.get("regenerations") or []:
        paths = set(regen.get("paths") or [])
        if paths and paths <= derived and regen.get("reproduces_parent"):
            out[regen.get("sha")] = "regeneration"
    return out


def compare(data, waivers: Optional[Dict[str, str]] = None) -> Result:
    """One verdict, or none; `waivers` maps an item to its owner source id."""
    data = _load_record(data)
    reference = _require(data, "reference")
    candidate = _require(data, "candidate")
    admission = _require(data, "admission")
    repeat = data.get("repeat")

    result = Result(record=data, verdict=NO_VERDICT)
    if not isinstance(repeat, dict):
        result.reason = "repeat_missing"
        result.notes.append("the repeated A (the noise floor) is not recorded: a "
                            "test can not be told from noise without it")
        return result
    result.notes.extend(note["detail"] for note in preflight(data))
    result.waived = dict(waivers or {})

    # 1. A run without a manifest is not reportable (AR1-46 shape).
    if not reference.get("paths"):
        result.reason = "manifest_missing"
        result.notes.append("the reference run carries no output manifest: the "
                            "compare is not reportable")
        return result
    if not candidate.get("paths"):
        result.reason = "manifest_missing"
        result.notes.append("the B run carries no output manifest")
        return result

    # 2. Shared state: A changed it, so it is restored before B runs.
    restore = ((data.get("shared_state") or {}).get("restore") or {})
    if restore.get("ok") is not True:
        result.reason = "restore_failed"
        result.notes.append("B is stopped: the shared state was not restored "
                            "(%s)" % restore.get("detail", "no verify record"))
        return result

    # 3. A stale A gives no verdict, however valid its metadata.
    if reference.get("tree_sha") != admission.get("main_tree_sha"):
        result.reason = "stale_a"
        result.notes.append("A ran on `%s`, `main` holds `%s` at admission"
                            % (reference.get("tree_sha"),
                               admission.get("main_tree_sha")))
        return result

    # 4. Every commit of the frozen head belongs to a step PR or the batch record.
    attribution = _attribution(data)
    for sha in data.get("commits") or []:
        if sha not in attribution:
            result.reason = "unattributed_commit"
            result.notes.append("commit `%s` belongs to no step PR, no batch merge "
                                "and no declared regeneration" % sha)
            return result

    # 5. Which B counts: the first complete attempt; a lost runner is repeated.
    attempts = [attempt for attempt in (data.get("attempts") or [])]
    result.attempts = attempts
    complete = [a for a in attempts if a.get("status") == "complete"]
    incomplete = [a for a in attempts if a.get("status") != "complete"]
    if incomplete:
        result.notes.append("%d attempt(s) incomplete and repeated, never counted "
                            "as a failed test: %s"
                            % (len(incomplete),
                               ", ".join(a.get("run_id", "?") for a in incomplete)))
    if not complete:
        result.reason = "b_missing"
        result.notes.append("no complete B attempt on the frozen head")
        return result
    counted = complete[0]
    later_green = [a for a in complete[1:]
                   if a.get("head") == counted.get("head")
                   and a.get("tree_sha") == counted.get("tree_sha")
                   and a.get("conclusion") == "green"]
    if counted.get("conclusion") != "green":
        if later_green:
            result.verdict = "FAIL"
            result.reason = "same_tree_flip"
            result.quarantined = True
            result.notes.append(
                "a green B (`%s`) after a failed B (`%s`) on the same head `%s`: "
                "a same-tree flip, not a pass"
                % (later_green[0].get("run_id"), counted.get("run_id"),
                   counted.get("head", "")[:7]))
            return result
        result.verdict = "FAIL"
        result.reason = "b_failed"
        return result

    # 6. The planted difference, in every path of the pre-registered manifest.
    manifest = set(reference.get("paths", {})) | set(candidate.get("paths", {})) \
        | set(repeat.get("paths", {}))
    planted_ref = reference.get("planted") or {}
    planted_b = candidate.get("planted") or {}
    untried = sorted(path for path in manifest
                     if not (planted_ref.get(path) and planted_b.get(path)))
    if untried:
        result.items = {path: NOT_MEASURED_ITEM for path in untried}
        result.verdict = "NOT_MEASURED"
        result.reason = "planted_not_tried"
        result.notes.append("the planted difference was not shown in: %s"
                            % ", ".join(untried))
        return result
    result.planted_checked = True

    # 7. Per item: the noise floor, then the two directions.
    tests_a, tests_b = reference.get("tests", {}), candidate.get("tests", {})
    paths_a, paths_b = reference.get("paths", {}), candidate.get("paths", {})
    tests_r, paths_r = repeat.get("tests", {}), repeat.get("paths", {})
    noisy = []
    for key, value in tests_a.items():
        other = tests_r.get(key)
        if not other or other.get("result") != value.get("result"):
            noisy.append(key)
    for path, value in paths_a.items():
        if paths_r.get(path) != value:
            noisy.append(path)

    undeclared = []
    changed_keys = set()
    for key, value in tests_a.items():
        if key not in tests_b:
            changed_keys.add(key)
            result.items[key] = MISSING
        elif tests_b[key].get("file_sha") != value.get("file_sha"):
            changed_keys.add(key)
            result.items[key] = CHANGED
    for key in tests_b:
        if key not in tests_a:
            changed_keys.add(key)
            result.items[key] = ADDED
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

    declared = _declarations(data)
    result.declared = declared
    declared_keys = {row["test"] for row in declared if row["kind"] != "outputs"} \
        | {row["path"] for row in declared if row["kind"] == "outputs"}

    # a declared change has to be present in B, in the direction declared
    added = _declared_names(declared, "tests_added")
    changed = _declared_names(declared, "tests_changed")
    removed = _declared_names(declared, "tests_removed")
    declared_paths = {row["path"] for row in declared if row["kind"] == "outputs"}
    missing_declared = []
    for name in sorted(added):
        if name not in tests_b or name in tests_a:
            missing_declared.append(name)
    for name in sorted(changed):
        if name not in tests_b or tests_b[name].get("file_sha") == \
                tests_a.get(name, {}).get("file_sha"):
            missing_declared.append(name)
    for name in sorted(removed):
        if name not in tests_a or name in tests_b:
            missing_declared.append(name)
    for path in sorted(declared_paths):
        if path not in paths_a or path not in paths_b or paths_a[path] == paths_b[path]:
            missing_declared.append(path)
    result.missing_declared = missing_declared

    for key in noisy:
        if key not in changed_keys:
            result.items[key] = NOT_MEASURED_ITEM
    for key in sorted(changed_keys):
        if key in noisy:
            result.items[key] = NOT_MEASURED_ITEM
        elif key in result.waived:
            result.notes.append("`%s` differs and is waived for this item" % key)
        elif key not in declared_keys:
            undeclared.append(key)
    result.undeclared = sorted(undeclared)

    # 9. R17: the pinned check's own summary and the host's run list, then the
    #    item-level rules, then the verdict.
    if missing_declared:
        result.verdict = "FAIL"
        result.reason = "declared_change_missing"
        return result
    if undeclared:
        result.verdict = "FAIL"
        result.reason = ("undeclared_drop"
                         if any(result.items[name] == MISSING for name in undeclared)
                         else "undeclared_change")
        return result
    unwaived = sorted(item for item, value in result.items.items()
                      if value == NOT_MEASURED_ITEM and item not in result.waived)
    if unwaived:
        result.verdict = "NOT_MEASURED"
        result.reason = "noise_floor"
        return result

    pinned = data.get("pinned_check")
    if not isinstance(pinned, dict):
        result.verdict = "NOT_MEASURED"
        result.reason = "pinned_check_missing"
        result.notes.append("the pinned check's summary is absent: for sprint 1 it "
                            "stands beside the script's verdict")
        return result
    changed_files = {_test_file(key) for key in changed_keys if "::" in key
                     and key in tests_a and key in tests_b}
    deleted_files = {_test_file(key) for key, value in tests_a.items()
                     if value and key not in tests_b
                     and all(other not in tests_b for other in tests_a
                             if _test_file(other) == _test_file(key))}
    if set(pinned.get("changed") or []) != changed_files             or set(pinned.get("deleted") or []) != deleted_files:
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
    known_trees = {candidate.get("frozen_head")} | {
        pr.get("merge_sha") for pr in data.get("prs", [])} | {
        attempt.get("head") for attempt in attempts}
    for run in data.get("host_runs") or []:
        if run.get("sha") not in known_trees:
            result.verdict = "FAIL"
            result.reason = "pinned_disagreement"
            result.notes.append("host run `%s` is for `%s`, which is not the frozen "
                                "head or an attempt's head"
                                % (run.get("run_id"), run.get("sha")))
            return result


    if undeclared == [] and any(value == NOT_MEASURED_ITEM for value in
                                result.items.values()) and result.waived:
        result.verdict = "PASS"
        result.reason = "declared_changes_present"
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


def _insert_run(conn, run: Dict[str, Any], arm: str, sprint: str,
                attempt_no: int) -> None:
    conn.execute(
        "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
        "manifest_hash, started_at, ended_at, status) VALUES(?, ?, ?, ?, ?, ?, "
        "?, ?, ?)",
        (run["run_id"], arm, sprint, attempt_no, run["tree_sha"],
         _manifest_hash(run), run.get("started_at"), run.get("ended_at"),
         run.get("status", "complete")))


def write(conn, ledger, result: Result, at: str = "") -> Optional[str]:
    """Write one verdict; None when the result carries none (nothing is written)."""
    data = result.record
    sprint = data.get("sprint")
    if not sprint:
        raise AbRefused("record_invalid", "no sprint")
    if result.verdict is None:
        return None
    if result.verdict not in schema.VERDICTS:
        raise AbRefused("verdict_unknown", str(result.verdict))
    existing = conn.execute("SELECT id, a_run, b_run FROM ab_verdicts WHERE sprint=?",
                            (sprint,)).fetchall()
    for row in existing:
        if row["a_run"] == data["reference"]["run_id"] and                 row["b_run"] == data["candidate"]["run_id"]:
            raise AbRefused("already_recorded",
                            f"the runs A `{row['a_run']}` / B `{row['b_run']}` already "
                            f"carry verdict `{row['id']}`; a recorded verdict is "
                            f"never rewritten")
    verdict_id = _verdict_id(conn, sprint)
    attempt_no = len(existing) + 1
    reference, repeat, candidate = (data["reference"], data["repeat"],
                                    data["candidate"])
    try:
        conn.execute("BEGIN")
        _insert_run(conn, reference, "A", sprint, attempt_no)
        _insert_run(conn, repeat, "A", sprint, attempt_no)
        _insert_run(conn, candidate, "B", sprint, attempt_no)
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
        for path, item in sorted(result.items.items()):
            conn.execute("INSERT INTO ab_items(id, verdict_id, path, result, "
                         "detail) VALUES(?, ?, ?, ?, ?)",
                         ("AI-%s-%d" % (verdict_id,
                                        sorted(result.items).index(path)),
                          verdict_id, path, item, result.reason))
        for item, source in sorted(result.waived.items()):
            conn.execute("INSERT INTO waivers(id, verdict_id, item, "
                         "owner_source_id, text, created_at) VALUES(?, ?, ?, ?, "
                         "?, ?)",
                         ("W-%s-%d" % (verdict_id, sorted(result.waived).index(item)),
                          verdict_id, item, source, "per-item waiver (AB-1)", at))
        event = ifc.Event(
            event_id="EV-%s" % verdict_id, kind="ab", entity_type="ab_verdict",
            entity_id=verdict_id, at=at, actor_role="governor",
            payload={"verdict": result.verdict, "reason": result.reason,
                     "sprint": sprint, "quarantined": result.quarantined})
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
