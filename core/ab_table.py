#!/usr/bin/env python3
"""The R5 table: one place where (what happened, what was declared) is judged.

`sprint_ab` compares two arms (R4) and this module says what each moved item is
worth (R5). It holds no state and touches no file: the table is data, the
judgement is one function, and the declarations are read once into a small
object that answers "which kinds name this item, and did a rename move it".
The same rows are written out in `docs/steps/S11-inc-B.md`.

Python 3.10, standard library only.
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

SAME, CHANGED, ADDED, GONE, MISSING = "same", "changed", "added", "gone", "missing"
NOT_MEASURED_ITEM = "not_measured"
ITEM_RESULTS = ("same", "changed", "missing", "not_measured", "added")
FILE_KINDS = ("added", "changed", "dropped")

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


def results_of(arm: Dict[str, Any]) -> Dict[str, str]:
    """{test id: result} of one arm, whether it was collected as text or objects."""
    return {name: (value.get("result") if isinstance(value, dict) else value)
            for name, value in (arm.get("tests") or {}).items()}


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
        self.before = set(results_of(runs.get("reference") or {}))
        self.after = set(results_of(runs.get("candidate") or {}))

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

    def late_names(self) -> List[str]:
        """The items a late declaration names, both sides of a rename."""
        out: List[str] = []
        for row in self.late:
            if row.get("kind") == "renamed":
                out.extend([row.get("from"), row.get("to")])
            else:
                out.append(row.get("test"))
        return [one for one in out if isinstance(one, str) and one]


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
