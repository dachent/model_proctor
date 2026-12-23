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


def _has_method(ids, method: str) -> bool:
    """Is a `Class.test` of this name among the ids, whatever its file?"""
    return any(one.split("::", 1)[1] == method for one in ids
               if "::" in one)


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
    """The declarations of one record, each checked against its own step.

    Every step is the PR's merge against its first parent: the facts hold, per
    merge, the test files and ids it changed. A row is true only when that step
    did exactly what the row says (a rename needs its `from` gone and its `to`
    new). The net result A to B is judged afterwards, so what two steps cancel
    out needs nothing, and no row is ever added up with another.
    """

    def __init__(self, facts: Dict[str, Any], moved: Dict[str, str] = None,
                 outputs: Sequence[str] = ()):
        self.moved = dict(moved or {})
        self.outputs = set(outputs or ())
        self.rows: List[Dict[str, Any]] = []
        self.late: List[Dict[str, Any]] = []
        for block in facts.get("declarations") or []:
            where = block.get("registered")
            for entry in block.get("entries") or []:
                row = dict(entry)
                row["registered"] = where
                row["pr"] = block.get("pr")
                (self.rows if where == "preregistered" else self.late).append(row)
        self.steps = {step.get("pr"): step for step in facts.get("steps") or []}
        runs = facts.get("runs") or {}
        self.before = set(results_of(runs.get("reference") or {}))
        after = results_of(runs.get("candidate") or {})
        self.after = set(after)
        self.after_results = after

    def fits(self, row: Dict[str, Any]) -> bool:
        """Did the row's own step do it, or the net result? (ruling 1a and 1c)"""
        return self._step_fits(row) or self._net_fits(row)

    def _net_fits(self, row: Dict[str, Any]) -> bool:
        """A row is true when the net result is the happened thing of that kind."""
        name = row.get("from") if row.get("kind") == "renamed" else row.get("test")
        if not isinstance(name, str):
            return False
        state = self.moved.get(name)
        if state is None:
            return False
        was = self.after_results.get(name)
        before = None
        for arm in ("reference", "repeat"):
            before = None
        is_output = name in self.outputs
        happened = happening(state, None, was, is_output)
        _row = row_for(happened)
        kinds = _row[2]
        kind = row.get("kind")
        return any(kind in group for group in kinds)

    def _step_fits(self, row: Dict[str, Any]) -> bool:
        """Did the row's own step do exactly what the row says? (ruling 1a)"""
        step = self.steps.get(row.get("pr"))
        if step is None:
            return False
        files = dict(step.get("files") or [])
        added = set(step.get("added") or [])
        dropped = set(step.get("dropped") or [])
        kept = set(step.get("kept") or [])
        kind = row.get("kind")
        if kind == "renamed":
            old, new = row.get("from"), row.get("to")
            if not (isinstance(old, str) and isinstance(new, str)):
                return False
            if "::" in old or "::" in new:
                return old in dropped and new in added
            return files.get(old) == "D" and files.get(new) == "A"
        test = row.get("test") or ""
        is_id = "::" in test
        path = test.split("::", 1)[0] if is_id else test
        renames = [one for one in step.get("renamed") or []]
        moved_to = {new for _old, new in renames}
        if not is_id and path not in files and "/tests/" not in path \
                and not path.startswith("tests/") and path not in self.outputs:
            return True            # a path outside the tests and the outputs
        if kind == "changed":
            if files.get(path) == "M":
                return True
            if not is_id:
                if path in moved_to:
                    return True    # the new path of a move: `changed` for it
                # the same PR may rename onto it by hand (edited while moved)
                for other in self.rows:
                    if other.get("kind") == "renamed" \
                            and other.get("pr") == row.get("pr") \
                            and other.get("to") == path \
                            and files.get(other.get("from")) == "D":
                        return True
                return False
            return (test in kept or test in added) and path in files
        if kind == "added":
            return (test in added) if is_id else files.get(path) == "A"
        if kind == "dropped":
            return (test in dropped) if is_id else files.get(path) == "D"
        if kind == "newly_skipped":
            touched_later = any(other.get("pr") != row.get("pr")
                                and any(one[0] == path
                                        for one in other.get("files") or [])
                                for other in self.steps.values())
            if is_id:
                return (path in files or test in kept or test in added) \
                    and (touched_later or self.after_results.get(test) == "skipped")
            return any(self.after_results.get(one) == "skipped"
                       for one in self.after if one.startswith(path + "::"))
        return False

    def counterpart(self, name: str) -> str:
        """The id on the other side of a true rename that names this one, or ""."""
        is_id = "::" in name
        path = name.split("::", 1)[0] if is_id else name
        method = name.split("::", 1)[1] if is_id else ""
        for row in self.rows:
            if row.get("kind") != "renamed" or not self.fits(row):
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
        """(the kinds of the true rows that name this item, whether a true rename moved it)."""
        is_id = "::" in name
        path = name.split("::", 1)[0] if is_id else name
        kinds, rename = set(), False
        for row in self.rows:
            if not self.fits(row):
                continue
            if row.get("kind") == "renamed":
                old, new = row["from"], row["to"]
                if is_id:
                    method = name.split("::", 1)[1]
                    to_id = new if "::" in new else "%s::%s" % (new, method)
                    from_id = old if "::" in old else "%s::%s" % (old, method)
                    if name == old and (to_id in self.after or (
                            "::" not in new and _has_method(self.after, method))):
                        rename = True
                    elif name == new and (from_id in self.before or (
                            "::" not in old and _has_method(self.before, method))):
                        rename = True
                    elif "::" not in old and path == old and (
                            to_id in self.after or _has_method(self.after, method)):
                        rename = True
                    elif "::" not in new and path == new and (
                            from_id in self.before or _has_method(self.before, method)):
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
        return (kinds | {"renamed"}) if rename else kinds, rename

    def identical(self, old: str, new: str) -> bool:
        """Did one step move `old` to `new` with the same bytes and mode?"""
        for step in self.steps.values():
            for pair in step.get("renamed") or []:
                if list(pair) == [old, new]:
                    return True
        return False

    def names(self) -> List[Dict[str, Any]]:
        return list(self.rows)

    def false_rows(self) -> List[str]:
        """The items whose own row is not true for its step (ruling 1a)."""
        out: List[str] = []
        for row in self.rows:
            if not self.fits(row):
                out.append(row.get("from") if row.get("kind") == "renamed"
                           else row.get("test"))
        return sorted({one for one in out if isinstance(one, str) and one})

    def declared_names(self) -> List[str]:
        """Every item an effective row names, a rename counted on both sides."""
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
