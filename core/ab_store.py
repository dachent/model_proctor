#!/usr/bin/env python3
"""Storage for a sprint A/B verdict (plan 4.3 S11-inc, AB-1; design row R6).

`store(record, ledger, conn, verdict_id)` runs the compare itself and writes, in
one transaction:

* every attempt the host reported for the frozen head, as its own B run row
  (the run id and the attempt number), then A and its repeat;
* the items of both arms, the waivers, and one `reason:<code>` item for a verdict
  that is not good;
* sprint 1's B as sprint 2's A, as the alias row `<sprint>:A=<run id>`, whose run
  must exist and be complete.

A second call with the same verdict id and the same content is "already"; other
content under a used id is refused (`verdict_differs`), and so is a run row whose
content differs. A refusal of the ledger is this module's exception, so the
command can report its code and exit 2 with nothing written.

Python 3.10, standard library only.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional

import sprint_ab as ab
import state_schema as schema


def _content(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _row(conn, table: str, key: str, value: str):
    return conn.execute("SELECT * FROM %s WHERE %s=?" % (table, key),
                        (value,)).fetchone()


def _exists(conn, run_id: str) -> Optional[Dict[str, Any]]:
    row = _row(conn, "ab_runs", "id", run_id)
    return None if row is None else dict(row)


def _attempt_rows(record) -> List[Dict[str, Any]]:
    """Every attempt of R3 as a B row, then A and its repeat."""
    runs = record.get("runs") or {}
    rows = []
    for one in ab.host_attempts(record):
        run_id = "%s#%s" % (one.get("run_id"), one.get("attempt", 1))
        state = ab.attempt_state(one)
        rows.append({"id": run_id, "arm": "B",
                     "tree_sha": (runs.get("candidate") or {}).get("tree_sha"),
                     "manifest_hash": (runs.get("candidate") or {}).get("manifest_sha256"),
                     "status": {"success": "complete", "failed": "failed",
                                "lost": "incomplete"}.get(state, "incomplete"),
                     "attempt_no": int(one.get("attempt", 1))})
    for arm in ("reference", "repeat"):
        run = runs.get(arm) or {}
        rows.append({"id": run.get("run_id"), "arm": "A",
                     "tree_sha": run.get("tree_sha"),
                     "manifest_hash": run.get("manifest_sha256"),
                     "status": run.get("status") or "incomplete",
                     "attempt_no": 1})
    return rows


def compared_paths(result, record) -> List[str]:
    """Every path of both arms — tests, tests-dir files, outputs — and the reason."""
    runs = record.get("runs") or {}
    paths = set()
    for arm in ("reference", "repeat", "candidate"):
        run = runs.get(arm) or {}
        for key in ("tests", "files", "outputs"):
            paths |= set(run.get(key) or {})
    paths = sorted(paths)
    if result.verdict not in (ab.PASS, ab.NO_OUTPUT_CHANGE):
        paths.append("reason:%s" % (result.reason or "unknown"))
    return paths


def _verdict_items(result, record) -> List[List[Any]]:
    """(id, path, result) for every compared path, from the judged items."""
    reference = record.get("runs") or {}
    paths = compared_paths(result, record)
    items = []
    for path in paths:
        state = (ab.NOT_MEASURED_ITEM if path.startswith("reason:")
                 else result.items.get(path, ab.SAME))
        items.append([None, path, state])
    return items


def store(record, ledger, conn, verdict_id: str, sprint: Optional[str] = None,
          waivers: Optional[Dict[str, str]] = None, at: str = "") -> Dict[str, Any]:
    """Run the compare and write every attempt, then the verdict, or nothing."""
    result = ab.compare(record, waivers=waivers)
    sprint = sprint or record.get("sprint") or ""
    if not sprint:
        raise ab.AbRefused("sprint_missing", "the record names no sprint")
    previous = _row(conn, "ab_verdicts", "id", verdict_id)
    if previous is not None:
        if previous["verdict"] == result.verdict and \
                previous["a_tree_sha"] == (record["runs"]["reference"] or {}).get("tree_sha"):
            return {"verdict_id": verdict_id, "stored": False, "reason": "already"}
        raise ab.AbRefused("verdict_differs",
                           "verdict %r is recorded with another content" % verdict_id)
    rows = _attempt_rows(record)
    try:
        conn.execute("BEGIN")
        for row in rows:
            seen = _exists(conn, row["id"])
            if seen is not None:
                if (seen["arm"], seen["tree_sha"], seen["manifest_hash"],
                        seen["status"]) == (row["arm"], row["tree_sha"],
                                            row["manifest_hash"], row["status"]):
                    continue
                raise ab.AbRefused("run_differs",
                                   "run %r is recorded with another content"
                                   % row["id"])
            ledger.record_ab_run(conn, row["id"], row["arm"], row["tree_sha"],
                                 row["manifest_hash"], sprint=sprint,
                                 attempt_no=row["attempt_no"],
                                 status=row["status"], at=at)
        reference = record["runs"]["reference"]
        candidate = record["runs"]["candidate"]
        repeat = record["runs"]["repeat"]
        alias = None
        prior = record.get("previous_sprint")
        if prior:
            stored = _exists(conn, "%s#%d" % (candidate["run_id"], 1))
            if stored is None or stored["status"] != "complete":
                raise ab.AbRefused("alias_run_missing",
                                   "the run %r the alias names is not a complete "
                                   "row" % candidate["run_id"])
            alias = {"run_id": "%s:A=%s" % (prior, candidate["run_id"]),
                     "arm": "A", "tree_sha": stored["tree_sha"],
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
        named = [row["test"] for row in result.declared
                 if row.get("registered") == "preregistered"]
        declared = []
        for path in compared_paths(result, record):
            if path.startswith("reason:"):
                continue
            if result.items.get(path) not in ("changed", "added", "missing"):
                continue
            if any(path == one or path.startswith(one + "::") for one in named):
                declared.append(path)
        waivers_rows = [(item, source, "waived by %s" % source)
                        for item, source in sorted((waivers
                                                    or record.get("waivers")
                                                    or {}).items())]
        ledger.record_verdict(
            conn, verdict_id, sprint, reference["run_id"], reference["tree_sha"],
            result.verdict, compared_paths(result, record),
            b_run="%s#%d" % (candidate["run_id"], 1),
            b_tree_sha=candidate["tree_sha"],
            a_repeat_run=repeat["run_id"],
            planted_checked=1 if result.planted_checked else 0,
            noise_floor=0, declared_changes=declared,
            items=_verdict_items(result, record), waivers=waivers_rows, at=at)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"verdict_id": verdict_id, "stored": True, "verdict": result.verdict,
            "runs": [row["id"] for row in rows] + ([alias["run_id"]] if alias else [])}
