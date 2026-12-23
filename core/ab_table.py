#!/usr/bin/env python3
"""The R5 table: one place where (what happened, what was declared) is judged.

`sprint_ab` compares two arms (R4) and this module says what each moved item is
worth (R5) and whether a declaration row names what really happened (G3). It
holds no state and touches no file: the table is data, the judgement is one
function that reads it, and the declarations are read once into a small object
that answers "which kinds name this item, and did a rename move it".

A row is `(what happened, ledger item, the kinds it needs, effect when they are
there, effect when they are not)`. "Needs" is a tuple of groups, and every group
must be satisfied by at least one of its alternatives — so an added test that is
skipped needs `added` (or a rename) and `newly_skipped`. The same rows are in
`docs/steps/S11-inc-B.md`.

Python 3.10, standard library only.
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

SAME, CHANGED, ADDED, GONE, MISSING = "same", "changed", "added", "gone", "missing"
NOT_MEASURED_ITEM = "not_measured"
ITEM_RESULTS = ("same", "changed", "missing", "not_measured", "added")
FILE_KINDS = ("added", "changed", "dropped")

#: happening, ledger item, the kind groups it needs, effect if they are there,
#: effect if they are not. Read in this order; the first row for a happening wins.
R5_TABLE = (
    ("renamed", "changed", (("renamed",),), "ok", "fail"),
    ("moved_edited", "changed", (("changed",),), "ok", "fail"),
    ("gone", "changed", (("dropped", "renamed"),), "ok", "fail"),
    ("changed", "changed", (("changed", "renamed"),), "ok", "fail"),
    ("changed_to_skip", "changed", (("newly_skipped",),), "ok", "fail"),
    ("changed_from_skip", "changed", (("changed", "renamed"),), "ok", "fail"),
    ("added", "added", (("added", "renamed"),), "ok", "fail"),
    ("added_skipped", "added", (("added", "renamed"), ("newly_skipped",)), "ok", "fail"),
    ("output_changed", "changed", (("changed",),), "ok", "fail"),
    ("output_added", "added", (("added",),), "ok", "fail"),
    ("output_gone", "changed", (("dropped",),), "ok", "fail"),
    ("missing", "missing", (), "not_measured", "not_measured"),
    ("red_in_b", "changed", (), "FAIL", "FAIL"),
)


def results_of(arm: Dict[str, Any]) -> Dict[str, str]:
    """{test id: result} of one arm, whether it was collected as text or objects."""
    return {name: (value.get("result") if isinstance(value, dict) else value)
            for name, value in (arm.get("tests") or {}).items()}


def happening(state: str, was, now, is_output: bool) -> str:
    """What really happened to one item, in the table's words."""
    if is_output:
        return {"changed": "output_changed", "added": "output_added",
                "gone": "output_gone", "missing": "missing"}.get(state, "missing")
    if state == ADDED:
        return "added_skipped" if now == "skipped" else "added"
    if state == GONE:
        return "gone"
    if state == CHANGED:
        if was == "pass" and now == "skipped":
            return "changed_to_skip"
        if was == "skipped" and now == "pass":
            return "changed_from_skip"
        return "changed"
    return "missing"


def row_for(name: str) -> Tuple[str, Tuple[Tuple[str, ...], ...], str, str]:
    for row in R5_TABLE:
        if row[0] == name:
            return row
    raise KeyError(name)


def judge_item(happening_: str, kinds: set) -> Tuple[str, str]:
    """(ledger item, effect) for one item, read from the one table."""
    _name, item, groups, effect, otherwise = row_for(happening_)
    met = all(any(one in kinds for one in group) for group in groups)
    return item, (effect if met else otherwise)


class Declared:
    """The effective declarations of one record, joined per item in merge order.

    Two steps may both declare one file (`changed` and `changed`, or a file added
    by one and changed by the next): their rows for one item are joined before
    they are judged — added + changed = added, added + dropped = nothing,
    changed + dropped = dropped. A merged declaration cannot be repaired, so
    without the join every sprint whose steps touch one file twice would fail.
    """

    #: the net kind of two rows for one item, whichever order the merges came in
    JOIN = {
        ("added", "changed"): "added", ("added", "dropped"): "",
        ("changed", "dropped"): "dropped", ("added", "added"): "added",
        ("changed", "changed"): "changed", ("dropped", "dropped"): "dropped",
        ("newly_skipped", "newly_skipped"): "newly_skipped",
    }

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
        self.joined: Dict[str, str] = {}
        for row in self.rows:
            if row.get("kind") == "renamed":
                continue
            test, kind = row["test"], row["kind"]
            was = self.joined.get(test, "")
            if not was:
                self.joined[test] = kind
                continue
            key = (was, kind) if (was, kind) in self.JOIN else (kind, was)
            pair = self.JOIN.get(key)
            self.joined[test] = kind if pair is None else pair

    def counterpart(self, name: str) -> str:
        """The id on the other side of a rename that names this one, or ""."""
        is_id = "::" in name
        path = name.split("::", 1)[0] if is_id else name
        method = name.split("::", 1)[1] if is_id else ""
        for row in self.rows:
            if row.get("kind") != "renamed":
                continue
            old, new = row["from"], row["to"]
            if not is_id:
                if name == old:
                    return new
                if name == new:
                    return old
                continue
            if name == old:
                return new if "::" in new else "%s::%s" % (new, method)
            if name == new:
                return old if "::" in old else "%s::%s" % (old, method)
            if "::" not in old and path == old:
                return "%s::%s" % (new, method)
            if "::" not in new and path == new:
                return "%s::%s" % (old, method)
        return ""

    def kinds(self, name: str) -> Tuple[set, bool]:
        """(the kinds that name this item, whether a rename moved it)."""
        is_id = "::" in name
        path = name.split("::", 1)[0] if is_id else name
        kinds, rename = set(), False
        for row in self.rows:
            if row.get("kind") != "renamed":
                continue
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
        own = self.joined.get(name)
        if own:
            kinds.add(own)
        if is_id:
            file_kind = self.joined.get(path)
            if file_kind in FILE_KINDS:
                kinds.add(file_kind)
        else:
            for test, kind in self.joined.items():
                if test.startswith(name + "::") and kind in FILE_KINDS:
                    kinds.add(kind)
        return (kinds | {"renamed"}) if rename else kinds, rename

    def names(self) -> List[Dict[str, Any]]:
        return list(self.rows)

    def declared_names(self) -> List[str]:
        """Every item any effective row names, a rename counted on both sides."""
        out: List[str] = []
        for row in self.rows:
            if row.get("kind") == "renamed":
                out.extend([row["from"], row["to"]])
            else:
                out.append(row["test"])
        return sorted({one for one in out if isinstance(one, str) and one})

    def renames(self) -> List[Tuple[str, str]]:
        return [(row["from"], row["to"]) for row in self.rows
                if row.get("kind") == "renamed"]

    def late_names(self) -> List[str]:
        """The items a late declaration names, both sides of a rename."""
        out: List[str] = []
        for row in self.late:
            if row.get("kind") == "renamed":
                out.extend([row.get("from"), row.get("to")])
            else:
                out.append(row.get("test"))
        return [one for one in out if isinstance(one, str) and one]


def judge_item(happening_: str, kinds: set) -> Tuple[str, str]:
    """(ledger item, effect) for one item, read from the one table."""
    _name, item, groups, effect, otherwise = row_for(happening_)
    met = all(any(one in kinds for one in group) for group in groups)
    return item, (effect if met else otherwise)
