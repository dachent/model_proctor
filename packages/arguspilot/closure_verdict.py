#!/usr/bin/env python3
"""closure_verdict — is this sprint's A/B verdict usable for this ticket? (AB-1)

The one reader the closure record and the Done gate ask. It answers three
questions about a recorded verdict, and refuses to be talked out of any of them
by a closer's summary:

1. **Is it reportable?** A verdict is an A/B comparison, and a comparison needs
   the manifest both arms ran. A verdict whose run carries no manifest hash, or
   whose two arms ran different manifests, is `manifest_missing` — not a
   comparison, so it closes nothing (5 #17, AR1-46's shape).
2. **Does it close?** (F4, the lead's correction of the draft)

   | verdict            | closes when |
   |--------------------|-------------|
   | `PASS`             | every item is `same` and undeclared, `changed`/`added` **and declared** for that item (or waived), or `missing`/`not_measured` **and waived** for exactly that item |
   | `NO OUTPUT CHANGE` | every item is `same`; a `changed` or `added` item is not this verdict |
   | `FAIL`             | every item that is not `same` carries the owner's waiver for **exactly that item** |
   | `NOT_MEASURED`     | the same as `FAIL`: a waiver per such item |
   | `INCOMPLETE`       | never — it is a lost run, recorded and repeated; **no waiver reaches it** (AB-1: a waiver covers an item, never the run) |

3. **What does it say per item?** Every item with its result, whether the
   verdict declared that change, and the waiver that covers it.

The reader re-walks the items instead of trusting the writer: a verdict row is
individually plausible and a waiver on one item must never stand for the whole
verdict. A waiver whose owner source is empty covers nothing (AUT-2: the source
is the owner's act).

Reads count found, read and failed: a verdict whose compared-path list cannot be
decoded is `verdict_undecodable`, an item for a path the verdict never compared
is `item_not_compared`, and a compared path given no item is `items_missing`. A
verdict that cannot be read is never a verdict that passes.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sqlite3
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureVerdict"
#: F4: the two verdicts that close on their own.
CLOSING_VERDICTS = ("PASS", "NO OUTPUT CHANGE")
#: The two that close only with the owner's waiver for every item that is not
#: `same`, and the one that never closes.
WAIVED_VERDICTS = ("FAIL", "NOT_MEASURED")
NEVER_CLOSING = ("INCOMPLETE",)
UNCHANGED = "same"
CHANGED = ("changed", "added")
ABSENT = ("missing", "not_measured")

CODES = (
    "store_unreadable",
    "verdict_missing",
    "verdict_undecodable",
    "manifest_missing",
    "items_missing",
    "item_not_compared",
    "items_all_same",
    "item_unwaived",
    "item_undeclared_change",
    "waiver_not_owner",
    "incomplete_is_no_verdict",
)


class VerdictRefused(RuntimeError):
    """A documented refusal: the question cannot be answered from this store."""

    def __init__(self, call, code, detail=None, counts=None):
        if code not in CODES:
            raise ValueError("%r is not a documented refusal code of %s"
                             % (code, INTERFACE))
        self.call = str(call)
        self.code = code
        self.detail = detail
        self.counts = dict(counts or {})
        parts = [f"{INTERFACE}.{self.call} refused: {code}"]
        if detail:
            parts.append(str(detail))
        super().__init__(": ".join(parts))


class Item(NamedTuple):
    """One compared path of a verdict, with what covers it."""

    path: str
    result: str
    declared: bool
    waiver: str = None


class Answer(NamedTuple):
    """What the reader found, and whether it closes (never a bare boolean)."""

    sprint: str = None
    verdict_id: str = None
    verdict: str = None
    usable: bool = False
    reportable: bool = False
    manifest: str = None
    items: tuple = ()
    reasons: tuple = ()
    counts: dict = None

    @property
    def codes(self):
        return [code for code, _detail in self.reasons]

    def as_dict(self):
        return {"sprint": self.sprint, "verdict_id": self.verdict_id,
                "verdict": self.verdict, "usable": self.usable,
                "reportable": self.reportable, "manifest": self.manifest,
                "items": [{"path": one.path, "result": one.result,
                           "declared": one.declared, "waiver": one.waiver}
                          for one in self.items],
                "reasons": [{"code": code, "detail": detail}
                            for code, detail in self.reasons],
                "counts": dict(self.counts or {})}


def _store_refusal(call, error):
    return VerdictRefused(call, "store_unreadable",
                          f"{type(error).__name__}: {error}")


def _row(conn, sql, args, call):
    try:
        return conn.execute(sql, args).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal(call, exc) from None


def _rows(conn, sql, args, call):
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error as exc:
        raise _store_refusal(call, exc) from None


def latest_verdict(conn, sprint):
    """The sprint's last recorded verdict: a row, or None; never a guess."""
    if not isinstance(sprint, str) or not sprint.strip():
        raise VerdictRefused("latest", "verdict_missing",
                             "a sprint is required to find its verdict")
    # N5: the order is the event sequence, not a text clock a caller supplies.
    # A row the log does not carry (a hand-written one) sorts last but is still
    # read, so an altered store never hides a verdict.
    return _row(conn, "SELECT v.* FROM ab_verdicts v LEFT JOIN events e "
                      "ON e.entity_type='ab_verdict' AND e.entity_id=v.id AND "
                      "e.kind='ab' WHERE v.sprint=? "
                      "ORDER BY COALESCE(e.seq, 0) DESC, v.rowid DESC LIMIT 1",
                (sprint,), "latest")


def judge(verdict, items, waivers, declared, compared=None):
    """F4's table, one place: (usable, [(code, detail)]).

    `items` is a list of (path, result); `waivers` maps a path to its owner
    source id; `declared` is the list of declared changed paths. A shape that is
    not that is refused here, so no caller can hand in a bare string and have it
    read as a list of paths.
    """
    reasons = []
    if not isinstance(items, (list, tuple)) or \
            any(not isinstance(one, (list, tuple)) or len(one) != 2
                for one in items):
        return False, [("items_missing",
                        f"items is a list of (path, result) pairs, not "
                        f"{type(items).__name__}")]
    if waivers is not None and not isinstance(waivers, dict):
        return False, [("waiver_not_owner",
                        f"the waivers are a mapping of item to owner source, "
                        f"not {type(waivers).__name__}")]
    if not isinstance(declared, (list, tuple)):
        declared = []
    if verdict in NEVER_CLOSING:
        return False, [("incomplete_is_no_verdict",
                        f"a {verdict} verdict is a lost run: it is recorded and "
                        f"repeated, and no waiver reaches it (AB-1)")]
    if verdict not in CLOSING_VERDICTS + WAIVED_VERDICTS:
        return False, [("verdict_undecodable",
                        f"{verdict!r} is not a verdict this reader knows")]
    if not items:
        return False, [("items_missing",
                        "a verdict names the paths it compared; this one names "
                        "none, so it proves nothing")]
    if verdict in CLOSING_VERDICTS:
        for path, result in items:
            is_declared = path in declared
            covered = path in waivers
            if result == UNCHANGED:
                if verdict == "PASS" and is_declared:
                    reasons.append((
                        "item_undeclared_change",
                        f"{path!r} is declared changed and is the same: the "
                        f"declared change is not present"))
                continue
            if verdict == "NO OUTPUT CHANGE":
                reasons.append(("item_undeclared_change",
                                f"{path!r} is {result}, so this is not a NO "
                                f"OUTPUT CHANGE"))
                continue
            if result in CHANGED:
                if not is_declared and not covered:
                    reasons.append((
                        "item_undeclared_change",
                        f"{path!r} changed without being declared; a PASS names "
                        f"every change (AB-1)"))
                continue
            if result in ABSENT and not covered:
                reasons.append((
                    "item_unwaived",
                    f"{path!r} is {result}; a {verdict} needs the owner's "
                    f"waiver for exactly that item (AB-1)"))
                continue
        return (not reasons), reasons
    # FAIL and NOT_MEASURED: one waiver per compared path that is not `same`,
    # and a compared path with no item at all **is** not measured (B3): the
    # writer stores these verdicts without complete items on purpose
    by_path = dict(items)
    paths = list(compared) if compared is not None else [path for path, _r in items]
    changed = [(path, by_path.get(path, "not_measured")) for path in paths
               if by_path.get(path, "not_measured") != UNCHANGED]
    if not changed and by_path:
        reasons.append(("items_all_same",
                        f"a {verdict} where every compared path is the same "
                        f"explains nothing it could close on"))
    for path, result in changed:
        if path not in waivers:
            reasons.append((
                "item_unwaived",
                f"{path!r} is {result} (a compared path with no item counts as "
                f"not measured); a {verdict} closes only with the owner's waiver "
                f"for exactly that item, never with a waiver elsewhere "
                f"(AB-1, AUT-2)"))
    return (not reasons), reasons


def _load(conn, verdict_id):
    """The verdict, its items, its waivers and the manifests of its arms."""
    if not isinstance(verdict_id, str) or not verdict_id.strip():
        raise VerdictRefused("assess", "verdict_missing",
                             f"a verdict is named by its id, not "
                             f"{type(verdict_id).__name__}")
    row = _row(conn, "SELECT * FROM ab_verdicts WHERE id=?",
               (verdict_id,), "assess")
    if row is None:
        raise VerdictRefused("assess", "verdict_missing",
                             f"no verdict {verdict_id!r}")
    try:
        compared = json.loads(row["compared_paths"] or "")
    except (TypeError, ValueError) as exc:
        raise VerdictRefused("assess", "verdict_undecodable",
                             f"{verdict_id!r} does not name its compared paths: "
                             f"{exc}") from None
    if not isinstance(compared, list):
        raise VerdictRefused("assess", "verdict_undecodable",
                             f"{verdict_id!r} names no list of paths")
    declared = []
    if row["declared_changes"] is not None:
        try:
            declared = json.loads(row["declared_changes"])
        except (TypeError, ValueError) as exc:
            raise VerdictRefused(
                "assess", "verdict_undecodable",
                f"{verdict_id!r} does not name its declared changes: {exc}")                 from None
        if not isinstance(declared, list):
            raise VerdictRefused(
                "assess", "verdict_undecodable",
                f"{verdict_id!r} names no list of declared changes")
    item_rows = _rows(conn, "SELECT path, result FROM ab_items WHERE "
                            "verdict_id=? ORDER BY rowid", (verdict_id,),
                      "assess")
    waiver_rows = _rows(conn, "SELECT item, owner_source_id, transferable "
                              "FROM waivers WHERE verdict_id=? ORDER BY rowid",
                        (verdict_id,), "assess")
    manifests = {}
    for name, run_id in (("a", row["a_run"]), ("b", row["b_run"])):
        run = _row(conn, "SELECT manifest_hash FROM ab_runs WHERE id=?",
                   (run_id,), "assess") if run_id else None
        manifests[name] = run["manifest_hash"] if run is not None else None
    return row, compared, declared, item_rows, waiver_rows, manifests


def assess(conn, verdict_id):
    """The whole walk for one verdict: reportable, then closing, item by item."""
    row, compared, declared, item_rows, waiver_rows, manifests = _load(
        conn, verdict_id)
    counts = {"found": len(item_rows), "read": 0, "failed": 0}
    items = []
    reasons = []
    for item_row in item_rows:
        # an item for a path the verdict did not compare is a row that means
        # nothing: it is counted as failed, never read into the verdict
        if item_row["path"] not in compared:
            counts["failed"] += 1
            reasons.append(("item_not_compared",
                            f"{item_row['path']!r} is not one of the compared "
                            f"paths, so this verdict does not compare it"))
            continue
        counts["read"] += 1
        items.append((item_row["path"], item_row["result"]))
    if row["verdict"] in CLOSING_VERDICTS:
        uncovered = [path for path in compared
                     if path not in [one[0] for one in items]]
        if uncovered:
            reasons.append(("items_missing",
                            f"{uncovered!r} compared and given no item, so "
                            f"this verdict proves nothing for it"))
    waivers = {}
    for waiver_row in waiver_rows:
        source = waiver_row["owner_source_id"]
        if not isinstance(source, str) or not source.strip():
            counts["failed"] += 1
            reasons.append(("waiver_not_owner",
                            f"the waiver of {waiver_row['item']!r} carries no "
                            f"owner source, so it is nobody's act (AUT-2)"))
            continue
        try:
            # N4: the register's own reader decides what an owner source is —
            # a tracker or PR comment id by the owner, never a transcript, a
            # store id or a word like "governor"
            grant_register.canonical_source(conn, "owner_comment", source)
        except Exception as exc:
            counts["failed"] += 1
            reasons.append(("waiver_not_owner",
                            f"the waiver of {waiver_row['item']!r} is sourced "
                            f"{source!r}, which the register does not accept as "
                            f"the owner's: {getattr(exc, 'detail', exc)}"))
            continue
        waivers[waiver_row["item"]] = source
    if counts["failed"] or reasons:
        # the verdict cannot be read as a comparison: a phantom item or a
        # compared path with no item means it reports nothing, whatever else it
        # says
        return Answer(sprint=row["sprint"], verdict_id=verdict_id,
                      verdict=row["verdict"], usable=False, reportable=False,
                      manifest=None, items=tuple(
                          Item(path, result, path in declared,
                               waivers.get(path))
                          for path, result in items),
                      reasons=tuple(reasons), counts=counts)
    manifest = _manifest(row["verdict"], manifests)
    if manifest is None:
        reasons.append(("manifest_missing",
                        "the arms of this verdict ran no manifest hash, so it is "
                        "not a comparison and reports nothing (5 #17, AB-1)"))
        return Answer(sprint=row["sprint"], verdict_id=verdict_id,
                      verdict=row["verdict"], usable=False, reportable=False,
                      manifest=None, items=tuple(
                          Item(path, result, path in declared, waivers.get(path))
                          for path, result in items),
                      reasons=tuple(reasons), counts=counts)
    closing, closing_reasons = judge(row["verdict"], items, waivers, declared,
                                     compared)
    reasons.extend(closing_reasons)
    return Answer(sprint=row["sprint"], verdict_id=verdict_id,
                  verdict=row["verdict"], usable=closing, reportable=True,
                  manifest=manifest,
                  items=tuple(Item(path, result, path in declared,
                                   waivers.get(path))
                              for path, result in items),
                  reasons=tuple(reasons), counts=counts)


def _manifest(verdict, manifests):
    """The manifest both arms ran, or None: one comparison, two arms, one manifest."""
    a_manifest, b_manifest = manifests.get("a"), manifests.get("b")
    if not a_manifest or not str(a_manifest).strip():
        return None
    if verdict in ("PASS", "FAIL", "NO OUTPUT CHANGE"):
        if not b_manifest or not str(b_manifest).strip():
            return None
    if b_manifest and a_manifest != b_manifest:
        return None
    return a_manifest


def assess_sprint(conn, sprint):
    """The sprint's latest verdict, assessed; no verdict is a refusal, not a pass."""
    row = latest_verdict(conn, sprint)
    if row is None:
        raise VerdictRefused("assess_sprint", "verdict_missing",
                             f"sprint {sprint!r} has no recorded verdict")
    return assess(conn, row["id"])


# ---------------------------------------------------------------------------
# The command line (CTL-1: the same library the record and the Done gate call).
# ---------------------------------------------------------------------------

def open_ledger(path):
    try:
        return ledger_module.Ledger.open(path)
    except schema.SchemaRefused as exc:
        raise VerdictRefused("open", "store_unreadable", str(exc)) from None
    except sqlite3.Error as exc:
        raise _store_refusal("open", exc) from None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Is this sprint's A/B verdict usable?")
    parser.add_argument("--db", required=True, help="the control.db to read")
    parser.add_argument("--sprint")
    parser.add_argument("--verdict")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    if bool(args.sprint) == bool(args.verdict):
        parser.error("name exactly one of --sprint and --verdict")
    ledger = None
    try:
        ledger = open_ledger(args.db)
        conn = ledger.connection()
        answer = assess_sprint(conn, args.sprint) if args.sprint \
            else assess(conn, args.verdict)
    except VerdictRefused as exc:
        print(json.dumps({"usable": False, "ok": False, "code": exc.code,
                          "detail": exc.detail,
                          "counts": exc.counts}, indent=2, sort_keys=True))
        return 2 if exc.code == "store_unreadable" else 1
    finally:
        if ledger is not None:
            ledger.close()
    body = answer.as_dict()
    body["ok"] = answer.usable
    print(json.dumps(body, indent=2, sort_keys=True))
    return 0 if answer.usable else 1


if __name__ == "__main__":
    sys.exit(main())
