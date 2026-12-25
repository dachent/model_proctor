#!/usr/bin/env python3
"""Storage for a sprint A/B verdict (plan 4.3 S11-inc, AB-1; design row R6).

`store(record, ledger, conn, verdict_id)` runs the compare itself and writes, in
one transaction:

* every attempt of every counted workflow on the frozen head as its own B run
  row (`<run id>#<attempt>`, with its status), then A and its repeat as A rows;
* one item for every compared path of both arms, the waivers, and one
  `reason:<code>` item for a verdict that is not good;
* sprint 1's B as sprint 2's A: the alias row `<sprint>:A=<run id>#<attempt>`
  with arm A and the tree and manifest hash of the stored run, which must exist
  and be complete.

A second call with the same verdict id and the same content is "already"; other
content under a used id is refused (`verdict_differs`), and so is a run row whose
content differs (`run_differs`). A refusal of the ledger is the command's result:
its code, exit 2, and nothing written.

Python 3.10, standard library only.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import ab_host as host
import interfaces as ifc
import sprint_ab as ab

#: The reasons a store refuses instead of writing a row: the evidence cannot be
#: judged at all (an edited record, a waiver nobody owns, an alias that is not A).
#: Everything else is stored as compare said it (G6): a short run is a fact.
REFUSED = frozenset({"record_disagrees", "invalid_waiver", "alias_mismatch"})
STATUS = {"success": "complete", "failed": "failed", "lost": "incomplete",
          "unfinished": "incomplete"}


def _storable(result) -> bool:
    return result.reason not in REFUSED


def _exists(conn, run_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM ab_runs WHERE id=?", (run_id,)).fetchone()
    return None if row is None else dict(row)


def _attempt_rows(record) -> List[Dict[str, Any]]:
    """Every attempt of R3 as a B row, then A and its repeat."""
    facts = record["facts"]
    candidate = facts["runs"]["candidate"]
    counted = set((facts["manifest"] or {}).get("workflows") or [])
    rows = []
    for one in (facts["host"] or {}).get("counted") or []:
        if one.get("name") not in counted:
            continue
        row_id = "%s#%s" % (one["run_id"], one["attempt"])
        status = STATUS.get(host.attempt_state(one), "incomplete")
        if row_id == "%s#%s" % (candidate["run_id"], candidate.get("attempt")) \
                and candidate["status"] == "complete":
            status = "complete"      # B's own report is complete: a finished red run
        rows.append({"id": row_id, "arm": "B",
                     "tree_sha": candidate["tree_sha"],
                     "manifest_hash": candidate["manifest_sha256"],
                     "status": status, "attempt_no": int(one["attempt"])})
    reference, repeat = facts["runs"]["reference"], facts["runs"]["repeat"]
    if not reference.get("alias_of"):
        rows.append({"id": "%s#%s" % (reference["run_id"],
                                      int(reference.get("attempt") or 1)),
                     "arm": "A", "tree_sha": reference["tree_sha"],
                     "manifest_hash": reference["manifest_sha256"],
                     "status": reference["status"],
                     "attempt_no": int(reference.get("attempt") or 1)})
    rows.append({"id": "%s#%s" % (repeat["run_id"], int(repeat.get("attempt") or 1)),
                 "arm": "A", "tree_sha": repeat["tree_sha"],
                 "manifest_hash": repeat["manifest_sha256"],
                 "status": repeat["status"],
                 "attempt_no": int(repeat.get("attempt") or 1)})
    return rows


def compared_paths(record, result) -> List[str]:
    """Every path of both arms, tests and files and outputs, and the reason."""
    facts = record["facts"]
    runs = facts["runs"]
    paths = set((facts.get("manifest") or {}).get("outputs") or [])
    for arm in ("reference", "repeat", "candidate"):
        run = runs.get(arm) or {}
        for key in ("tests", "files", "outputs"):
            paths |= set(run.get(key) or {})
    paths |= set(result.items) | set(result.undeclared) | set(result.missing_declared)
    paths = sorted(paths)
    if result.verdict not in (ab.PASS, ab.NO_OUTPUT_CHANGE):
        paths.append("reason:%s" % (result.reason or "unknown"))
    return paths


def _output_items(record) -> List[List[Any]]:
    """One row per output file that is not a whole document (ruling G2).

    `core/replay_suite.judge_output` is the one answer about one file's bytes, and
    `is_replay_output` says which manifest paths it is asked about: only the paths
    under `replay/`. A file that says FAIL, or one that is empty, half-written or
    of another shape, is stored as `output:<path>`, not measured, so the Done that
    reads the verdict sees it and refuses; a good file adds no row, and a plain
    output -- a plot, a table -- keeps the compare's own rule and adds none.
    """
    import replay_suite

    facts = (record or {}).get("facts") or {}
    runs = facts.get("runs") or {}
    out = []
    for path in list((facts.get("manifest") or {}).get("outputs") or []):
        if not replay_suite.is_replay_output(path):
            continue          # a plain output keeps the compare's own rule
        states = []
        for arm in ("reference", "repeat", "candidate"):
            folder = (runs.get(arm) or {}).get("folder")
            if not folder:
                continue
            try:
                states.append(replay_suite.judge_output(
                    (Path(folder) / path).read_bytes()))
            except OSError:
                states.append(replay_suite.UNUSABLE)
        if states and all(one == replay_suite.GOOD for one in states):
            continue
        out.append([None, "output:%s" % path, ab.NOT_MEASURED_ITEM])
    return out


def _items(record, result) -> List[List[Any]]:
    """One item per compared path; a verdict that is not good carries its reason."""
    out = []
    for path in compared_paths(record, result):
        if path.startswith("reason:"):
            out.append([None, path, ab.NOT_MEASURED_ITEM])
        else:
            out.append([None, path, result.items.get(path, ab.SAME)])
    out.extend(_output_items(record))
    return out


def _waivers_ok(record, waivers) -> Dict[str, str]:
    """Every waiver needs an owner source, and that is answered before anything.

    The compare checks the same list (`ab._waivers`, `ab._owner_source`) but only
    once it reaches its item table: a verdict that stops earlier -- a red test in
    B, a stale A -- would reach the store with a waiver nobody owns, and the store
    would write it. So the store asks first, with the compare's own answer and its
    own code, and writes nothing when the answer is no.
    """
    named = dict(waivers) if waivers is not None else ab._waivers(
        (record or {}).get("spec"))
    for item in sorted(named):
        if not ab._owner_source(named[item]):
            raise ab.AbRefused("invalid_waiver",
                               "a waiver needs an owner source id, and %r names %r"
                               % (item, named[item]))
    return named


def store(record, ledger, conn, verdict_id: str, sprint: Optional[str] = None,
          waivers: Optional[Dict[str, str]] = None, at: str = "") -> Dict[str, Any]:
    """Run the compare and write every attempt, then the verdict, or nothing."""
    named = (record or {}).get("sprint") or ""
    sprint = sprint or named
    if not isinstance(sprint, str) or not sprint.strip():
        raise ab.AbRefused("sprint_missing", "the record names no sprint")
    if sprint != named:
        raise ab.AbRefused("verdict_differs",
                           "the store names sprint %r, the record %r" % (sprint, named))
    waivers = _waivers_ok(record, waivers)
    result = ab.compare(record, waivers=waivers)
    if not _storable(result):
        raise ab.AbRefused(result.reason,
                           "; ".join(result.problems) or "the record is not usable")
    record = result.record
    rows = _attempt_rows(record)
    reference = record["facts"]["runs"]["reference"]
    candidate = record["facts"]["runs"]["candidate"]
    repeat = record["facts"]["runs"]["repeat"]
    items = _items(record, result)
    waived = dict(result.waived)
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise ab.AbRefused("lock_held", "another writer holds the store") from None
        raise ab.AbRefused("schema_refused", "the store cannot be written: %s" % exc)
    try:
        previous = conn.execute("SELECT * FROM ab_verdicts WHERE id=?",
                                (verdict_id,)).fetchone()
        if previous is not None:
            if not _same_verdict(conn, previous, result, rows, items, waived,
                                 reference, sprint, record):
                raise ab.AbRefused("verdict_differs",
                                   "verdict %r is recorded with another content"
                                   % verdict_id)
            conn.execute("ROLLBACK")
            return {"verdict_id": verdict_id, "stored": False, "verdict":
                    result.verdict, "reason": "already", "runs": []}
        for row in rows:
            seen = _exists(conn, row["id"])
            if seen is not None:
                same = (seen["arm"], seen["tree_sha"], seen["manifest_hash"])
                if same == (row["arm"], row["tree_sha"], row["manifest_hash"]) and (
                        seen["status"] == row["status"]
                        or {seen["status"], row["status"]} <= {"complete", "failed"}):
                    continue      # one end of a run is one end, whichever word
                if seen["status"] == "incomplete" and row["status"] in ("complete",
                                                                       "failed") \
                        and (seen["arm"], seen["tree_sha"], seen["manifest_hash"]) == \
                        (row["arm"], row["tree_sha"], row["manifest_hash"]):
                    revision = ledger.current_revision(conn, "ab_run", row["id"])
                    ledger.advance_ab_run(conn, row["id"], "running",
                                          expected_revision=revision, at=at)
                    revision = ledger.current_revision(conn, "ab_run", row["id"])
                    ledger.advance_ab_run(conn, row["id"], row["status"],
                                          expected_revision=revision, at=at)
                    continue
                raise ab.AbRefused("run_differs",
                                   "run %r is recorded with another content"
                                   % row["id"])
            ledger.record_ab_run(conn, row["id"], row["arm"], row["tree_sha"],
                                 row["manifest_hash"], sprint=sprint,
                                 attempt_no=row["attempt_no"],
                                 status=row["status"], at=at)
        alias = None
        a_run = "%s#%s" % (reference["run_id"], int(reference.get("attempt") or 1))
        a_tree = reference["tree_sha"]
        if reference.get("alias_of"):
            stored = _exists(conn, str(reference["alias_of"]))
            if stored is None or stored["status"] != "complete":
                raise ab.AbRefused("alias_run_missing",
                                   "the run %r the alias names is not a complete row"
                                   % reference["alias_of"])
            if stored["arm"] != "B" or stored["tree_sha"] != reference["tree_sha"] \
                    or stored["manifest_hash"] != reference["manifest_sha256"] \
                    or stored["sprint"] == sprint:
                raise ab.AbRefused("alias_run_missing",
                                   "the run %r the alias names is not another "
                                   "sprint's B on this tree and manifest"
                                   % reference["alias_of"])
            a_run = "%s:A=%s" % (sprint, reference["alias_of"])
            a_tree = stored["tree_sha"]
            alias = {"run_id": a_run, "arm": "A", "tree_sha": stored["tree_sha"],
                     "manifest_hash": stored["manifest_hash"],
                     "status": stored["status"], "attempt_no": 1}
            seen = _exists(conn, alias["run_id"])
            if seen is None:
                ledger.record_ab_run(conn, alias["run_id"], alias["arm"],
                                     alias["tree_sha"], alias["manifest_hash"],
                                     sprint=sprint, attempt_no=1,
                                     status=alias["status"], at=at)
            elif (seen["tree_sha"], seen["manifest_hash"]) != (alias["tree_sha"],
                                                              alias["manifest_hash"]):
                raise ab.AbRefused("run_differs", alias["run_id"])
        b_run = _b_run_id(record, rows)
        b_tree = candidate["tree_sha"] if b_run else None
        ledger.record_verdict(
            conn, verdict_id, sprint, a_run, a_tree, result.verdict,
            [path for _ident, path, _state in items],
            b_run=b_run, b_tree_sha=b_tree,
            a_repeat_run="%s#%s" % (repeat["run_id"],
                                    int(repeat.get("attempt") or 1)),
            planted_checked=1 if result.planted_checked else 0,
            noise_floor=None, declared_changes=result.declared,
            items=items,
            waivers=[(item, source, "waived by %s" % source)
                     for item, source in sorted(waived.items())], at=at)
        conn.execute("COMMIT")
    except (ab.AbRefused, ifc.InterfaceRefused):
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return {"verdict_id": verdict_id, "stored": True, "verdict": result.verdict,
            "reason": result.reason,
            "runs": [row["id"] for row in rows] + ([alias["run_id"]] if alias else [])}


def _same_verdict(conn, previous, result, rows, items, waived, reference, sprint,
                  record):
    """Is the stored verdict the same one, in every part compare decided?"""
    if previous["verdict"] != result.verdict:
        return False
    if previous["sprint"] != sprint:
        return False
    if previous["a_tree_sha"] != reference["tree_sha"]:
        return False
    candidate = record["facts"]["runs"]["candidate"]
    repeat = record["facts"]["runs"]["repeat"]
    b_run = _b_run_id(record, rows)
    if previous["b_run"] != b_run:
        return False
    if previous["b_tree_sha"] != (candidate["tree_sha"] if b_run else None):
        return False
    if previous["a_repeat_run"] != "%s#%s" % (repeat["run_id"],
                                              int(repeat.get("attempt") or 1)):
        return False
    if previous["planted_checked"] != (1 if result.planted_checked else 0):
        return False
    stored_items = {row["path"]: row["result"] for row in
                    conn.execute("SELECT path, result FROM ab_items WHERE verdict_id=?",
                                 (previous["id"],)).fetchall()}
    if stored_items != {path: state for _ident, path, state in items}:
        return False
    stored_waivers = {row["item"]: row["owner_source_id"] for row in
                      conn.execute("SELECT item, owner_source_id FROM waivers "
                                   "WHERE verdict_id=?", (previous["id"],)).fetchall()}
    if stored_waivers != dict(waived):
        return False
    if json.loads(previous["declared_changes"] or "[]") != list(result.declared):
        return False
    return True


def _b_run_id(record, rows) -> Optional[str]:
    """The candidate's own attempt, when the host ran it at all."""
    candidate = record["facts"]["runs"]["candidate"]
    wanted = "%s#%s" % (candidate["run_id"], candidate.get("attempt"))
    return wanted if any(row["id"] == wanted and row["arm"] == "B"
                         for row in rows) else None
