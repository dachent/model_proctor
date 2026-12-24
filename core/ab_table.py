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


def _in_scope(path: str) -> bool:
    return path.startswith("tests/") or "/tests/" in path


def _is_id(name: str) -> bool:
    return isinstance(name, str) and "::" in name


def _method(name: str) -> str:
    return name.split("::", 1)[1] if _is_id(name) else ""


class Declared:
    """The declarations of one record, each checked against its own step.

    Every step is a pull request's merge against its first parent (`facts
    ["steps"]`): the test files it made, changed or dropped and the ids that came
    or went over all test files of its two trees. A row is true only when that
    step did exactly what the row says — `added` an id the step brought,
    `dropped` one it lost, `renamed` only a `from` gone and a `to` new, `changed`
    a file it touched (or the `to` of its own true move) or an id it touched or
    whose result changed. A row is never true because the net result changed
    somewhere else: that fallback accepted a lost test renamed onto an existing
    one. Whatever a step changed and no true row of that step covers stays
    undeclared — a later step undoing or renaming it changes nothing; only the
    results (pass, fail, skip) and the outputs are judged net, A to B.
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
        self.step_list = list(facts.get("steps") or [])
        self.steps: Dict[Any, List[Dict[str, Any]]] = {}
        for step in self.step_list:
            for number in step.get("prs") or [step.get("pr")]:
                self.steps.setdefault(number, []).append(step)
        self.up = {step.get("merge"): step.get("first_parent") for step in self.step_list}
        order = (facts.get("git") or {}).get("commits") or []
        self.pos = {sha: number for number, sha in enumerate(order)}
        line = (facts.get("git") or {}).get("line") or []
        self.line = {sha: number for number, sha in enumerate(line)}
        runs = facts.get("runs") or {}
        self.before_results = results_of(runs.get("reference") or {})
        self.after_results = results_of(runs.get("candidate") or {})
        self.before = set(self.before_results)
        self.after = set(self.after_results)
        ids = (facts.get("git") or {}).get("ids") or {}
        self.base_ids = {one for rows in (ids.get("base") or {}).values() for one in rows}
        self.head_ids = {one for rows in (ids.get("head") or {}).values() for one in rows}
        taken = set()
        for step in self.step_list:
            taken |= set(step.get("gone") or {}) | set(step.get("new") or {})
        self.unseen = {one for one, state in self.moved.items()
                       if "::" in one and state in (ADDED, GONE)
                       and one not in taken}
        entries = (facts.get("tests_files") or {})
        self.base_files = entries.get("base") or (runs.get("reference") or {}).get("files") or {}
        self.head_files = entries.get("head") or (runs.get("candidate") or {}).get("files") or {}
        self._truth: Dict[int, bool] = {}
        self._cache: Dict[Any, Any] = {}

    # -- one row, one step -------------------------------------------------
    def step_of(self, row: Dict[str, Any]):
        """Every step that names the row's pull request (a carried PR names two)."""
        return self.steps.get(row.get("pr")) or []

    def _files(self, step) -> Dict[str, str]:
        return step.get("files") or {}

    def _rename_sides(self, step) -> set:
        key = ("sides", id(step))
        if key not in self._cache:
            self._cache[key] = {one for pair in step.get("renamed") or [] for one in pair}
        return self._cache[key]

    def _rename_tos(self, step) -> set:
        """The `to` of every true file rename row of this step."""
        key = ("tos", id(step))
        if key not in self._cache:
            found = set()
            for row in self.rows:
                if row.get("kind") == "renamed" and step in self.step_of(row) \
                        and not _is_id(row.get("from")) and not _is_id(row.get("to")) \
                        and self.true(row):
                    found.add(row["to"])
            self._cache[key] = found
        return self._cache[key]

    def _id_exists_after(self, name: str, step) -> bool:
        gone, came = step.get("gone") or {}, step.get("new") or {}
        if name in gone:
            return False
        if name in came:
            return True
        path = name.split("::", 1)[0]
        info = (step.get("changed_ids") or {}).get(path)
        return True if info is None else name in (info.get("after") or [])

    def _touched(self, name: str, step) -> bool:
        path = name.split("::", 1)[0]
        if name in (step.get("gone") or {}) or name in (step.get("new") or {}):
            return True
        sides = self._rename_sides(step)
        files = self._files(step)
        if path in files or path in sides:
            return True
        for one in (step.get("modules") or {}).get(path) or []:
            if one in files or one in sides:
                return True
        return False

    def true(self, row: Dict[str, Any]) -> bool:
        """Did the row's own step do exactly what the row says? (ruling 1a)"""
        key = id(row)
        if key in self._truth:
            return self._truth[key]
        self._truth[key] = False          # a rename row cannot make itself true
        ok = False
        if row.get("registered") == "preregistered":
            ok = any(self._true_in(row, step) for step in self.step_of(row))
        self._truth[key] = ok
        return ok

    def _true_in(self, row: Dict[str, Any], step) -> bool:
        kind = row.get("kind")
        if kind == "renamed":
            return self._rename_true(row, step)
        name = row.get("test")
        if not isinstance(name, str) or not name:
            return False
        if name in self.outputs:
            state = self.moved.get(name)
            return {"added": ADDED, "dropped": GONE,
                    "changed": CHANGED}.get(kind) == state
        path = name.split("::", 1)[0]
        files = self._files(step)
        if kind == "newly_skipped":
            return self._skip_true(name, step, path)
        if _is_id(name):
            if name in self.unseen:
                return self._unseen_true(row, step, name)
            if kind == "added":
                return name in (step.get("new") or {})
            if kind == "dropped":
                return name in (step.get("gone") or {})
            if kind == "changed":
                return self._changed_id_true(name, step, path)
            return False
        if not _in_scope(path):
            return True            # a path outside the tests and the outputs
        status = files.get(path)
        if kind == "added":
            return status == "A"
        if kind == "dropped":
            return status == "D"
        if kind == "changed":
            if status == "M":
                return True
            return path in self._rename_tos(step)
        return False

    def _unseen_true(self, row: Dict[str, Any], step, name: str) -> bool:
        """A row for an id no tree reader sees: the results and a touched file decide."""
        kind = row.get("kind")
        was, now = self.before_results.get(name), self.after_results.get(name)
        if kind == "added":
            ok = name in self.after and name not in self.before
        elif kind == "dropped":
            ok = name in self.before and name not in self.after
        elif kind == "changed":
            ok = name in self.before and name in self.after and was != now
        elif kind == "newly_skipped":
            ok = now == "skipped"
        else:
            ok = False
        if not ok:
            return False
        path = name.split("::", 1)[0]
        files = self._files(step)
        sides = self._rename_sides(step)
        if path in files or path in sides:
            return True
        return any(one in files or one in sides
                   for one in (step.get("modules") or {}).get(path) or [])

    def _changed_id_true(self, name: str, step, path: str) -> bool:
        if not self._id_exists_after(name, step):
            return False
        files = self._files(step)
        sides = self._rename_sides(step)
        if files.get(path) == "M" or path in sides:
            return True
        for one in (step.get("modules") or {}).get(path) or []:
            if files.get(one) == "M" or one in sides:
                return True
        was, now = self.before_results.get(name), self.after_results.get(name)
        return (name in self.before and name in self.after and was != now)

    def _is_later(self, other, step) -> bool:
        """Is `other` after `step` on the first-parent line (regeneration commits too)?"""
        here = self.line.get(step.get("merge"))
        there = self.line.get(other.get("merge"))
        if here is not None and there is not None:
            return there < here          # the line is newest first
        current = other.get("first_parent")
        for _ in range(len(self.step_list) + 2):
            if current == step.get("merge"):
                return True
            found = self.up.get(current)
            if not found or found == current:
                return False
            current = found
        return False

    def _later_touched(self, name: str, step) -> bool:
        """Did a step after this one touch the id's file (and so end its skip)?"""
        path = name.split("::", 1)[0]
        for other in self.step_list:
            if other is step or not self._is_later(other, step):
                continue
            files = self._files(other)
            sides = self._rename_sides(other)
            if path in files or path in sides:
                return True
            if any(one in files or one in sides
                   for one in (other.get("modules") or {}).get(path) or []):
                return True
            if name in (other.get("gone") or {}) or name in (other.get("new") or {}):
                return True
        return False

    def _skip_true(self, name: str, step, path: str) -> bool:
        """`newly_skipped`: a statement about the results (ruling 1, 3)."""
        if _is_id(name):
            if not self._id_exists_after(name, step):
                return False
            if self.after_results.get(name) == "skipped":
                if self._touched(name, step):
                    return True
                return self.before_results.get(name) == "skipped"   # an environment skip
            # the skip ended later: the row was true when its own step made it
            return self._touched(name, step) and self._later_touched(name, step)
        if not self._touched(path, step):
            return False
        return any(value == "skipped" for key, value in self.after_results.items()
                   if key.startswith(path + "::"))

    def _rename_true(self, row: Dict[str, Any], step) -> bool:
        old, new = row.get("from"), row.get("to")
        if not (isinstance(old, str) and isinstance(new, str) and old and new):
            return False
        if _is_id(old) != _is_id(new):
            return False
        if _is_id(old):
            return old in (step.get("gone") or {}) and new in (step.get("new") or {})
        files = self._files(step)
        return files.get(old) == "D" and files.get(new) == "A"

    # -- the step's own items and what the rows cover ----------------------
    def _changed_file_edit(self, step, path: str) -> bool:
        """Is the edit of a moved-onto file named by a `changed` row of its step?"""
        for row in self.rows:
            if step not in self.step_of(row) or not self.true(row):
                continue
            if row.get("kind") == "changed":
                test = row.get("test") or ""
                if test == path or test.startswith(path + "::"):
                    return True
        return False

    def _covers(self, row: Dict[str, Any], step) -> set:
        """The step's items this true row names (a file covers its ids by the table)."""
        covered = set()
        kind = row.get("kind")
        files = self._files(step)
        if kind == "renamed":
            old, new = row["from"], row["to"]
            if _is_id(old) or _is_id(new):
                covered.add(old)
                covered.add(new)
                return covered
            covered.add(old)
            identical = [list(pair) for pair in step.get("renamed") or []]
            if [old, new] in identical or self._changed_file_edit(step, new):
                covered.add(new)
            gone_methods = {_method(one) for one, home in
                            (step.get("gone") or {}).items() if home == old}
            came_methods = {_method(one) for one, home in
                            (step.get("new") or {}).items() if home == new}
            paired = gone_methods & came_methods
            for one, path in (step.get("gone") or {}).items():
                if path == old and _method(one) in paired:
                    covered.add(one)
            for one, path in (step.get("new") or {}).items():
                if path == new and _method(one) in paired:
                    covered.add(one)
            return covered
        name = row.get("test") or ""
        path = name.split("::", 1)[0]
        if not _is_id(name):
            status = files.get(path)
            if status == "M" and kind == "changed":
                covered.add(path)
            elif status == "A" and kind in ("added", "renamed"):
                covered.add(path)
                for one, home in (step.get("new") or {}).items():
                    if home == path:
                        covered.add(one)
            elif status == "D" and kind in ("dropped", "renamed"):
                covered.add(path)
                for one, home in (step.get("gone") or {}).items():
                    if home == path:
                        covered.add(one)
            return covered
        if kind in ("added", "renamed") and name in (step.get("new") or {}):
            covered.add(name)                # a new id, by an added or a rename row
        if kind in ("dropped", "renamed") and name in (step.get("gone") or {}):
            covered.add(name)                # a lost id, by a dropped or a rename row
        if kind == "changed" and (files.get(path) == "M"
                                  or path in self._rename_tos(step)):
            covered.add(path)      # an id row `changed` still covers its file
        return covered

    def uncovered(self) -> Dict[str, List[str]]:
        """{step key: the step's items that no true row of that step covers}."""
        out: Dict[str, List[str]] = {}
        for step in self.step_list:
            items = set(step.get("files") or {})
            items |= set(step.get("gone") or {})
            items |= set(step.get("new") or {})
            covered: set = set()
            for row in self.rows:
                if step in self.step_of(row) and self._true_in(row, step):
                    covered |= self._covers(row, step)
            left = sorted(items - covered)
            if left:
                out[step.get("merge") or str(step.get("pr"))] = left
        return out

    # -- what a name's true rows say ---------------------------------------
    def _paired(self, step, old: str, new: str, name: str) -> bool:
        """Does a file move cover this id's Class.method (same on both sides)?"""
        method = _method(name)
        if not method:
            return False
        gone = {_method(one) for one, home in (step.get("gone") or {}).items()
                if home == old}
        came = {_method(one) for one, home in (step.get("new") or {}).items()
                if home == new}
        return method in gone and method in came

    def _ordered_renames(self, backwards: bool):
        rows = [row for row in self.rows
                if row.get("kind") == "renamed" and self.true(row)]
        rows.sort(key=lambda row: self.line.get(self.step_of(row)[0].get("merge")
                                               if self.step_of(row) else "", -1),
                  reverse=not backwards)
        return rows

    def _one_back(self, name: str) -> str:
        for row in self._ordered_renames(backwards=True):
            if row.get("kind") != "renamed" or not self.true(row):
                continue
            old, new = row["from"], row["to"]
            if name == new:
                return old
            if _is_id(name) and not _is_id(new):
                path = name.split("::", 1)[0]
                if path == new and not _is_id(old) \
                        and any(self._paired(one, old, new, name)
                                for one in self.step_of(row)):
                    return "%s::%s" % (old, _method(name))
        return ""

    def _one_forward(self, name: str) -> str:
        for row in self._ordered_renames(backwards=False):
            if row.get("kind") != "renamed" or not self.true(row):
                continue
            old, new = row["from"], row["to"]
            if name == old:
                return new
            if _is_id(name) and not _is_id(old):
                path = name.split("::", 1)[0]
                if path == old and not _is_id(new) \
                        and any(self._paired(one, old, new, name)
                                for one in self.step_of(row)):
                    return "%s::%s" % (new, _method(name))
        return ""

    def back(self, name: str) -> str:
        """The name this item had at the base, following true moves backwards."""
        for _ in range(32):
            found = self._one_back(name)
            if not found or found == name:
                return name
            name = found
        return name

    def forward(self, name: str) -> str:
        """The name this item has after every true move, in step order.

        One pass over the true rename rows as the line lists them, so a name used
        again later is not chased backwards (a→t, t→a, a→t ends at t), and a
        file moved with the item in it carries an id the tree reader never saw.
        Within one step the id rows go first: a `renamed` of the test is what the
        file move then leaves alone, and a file row read first would lose it.
        """
        rows = self._ordered_renames(backwards=False)
        ordered = []
        for row in rows:
            steps = self.step_of(row)
            where = self.line.get(steps[0].get("merge")) if steps else None
            ordered.append((where if where is not None else -1,
                            0 if _is_id(row.get("from")) or _is_id(row.get("to"))
                            else 1, row))
        for _where, _kind, row in sorted(ordered, key=lambda one: (-one[0], one[1])):
            if row.get("kind") != "renamed" or not self.true(row):
                continue
            old, new = row["from"], row["to"]
            if name == old:
                name = new
            elif _is_id(name) and not _is_id(old) and not _is_id(new):
                if name.split("::", 1)[0] == old:
                    name = "%s::%s" % (new, _method(name))
        return name

    def counterpart(self, name: str) -> str:
        """The name on the other side of a true rename that names this one, or ""."""
        found = self._one_back(name) or self._one_forward(name)
        return found

    def kind_of(self, name: str) -> str:
        return self.moved.get(name) or ""

    def covers_unseen(self, name: str, state: str) -> bool:
        """Does a true row account for an id only the results know?"""
        if self.names_id(name):
            return True
        path = name.split("::", 1)[0]
        method = name.split("::", 1)[1] if "::" in name else ""
        for row in self.rows:
            if not self.true(row):
                continue
            kind = row.get("kind")
            if kind == "renamed":
                old, new = row.get("from"), row.get("to")
                if _is_id(old) or _is_id(new):
                    continue
                if path == old and "%s::%s" % (new, method) in self.after:
                    return True
                if path == new and "%s::%s" % (old, method) in self.before:
                    return True
                continue
            test = row.get("test") or ""
            if test != path:
                continue
            if kind == "dropped" and state == GONE:
                return True
            if kind == "added" and state == ADDED:
                return True
        return False

    def names_id(self, name: str) -> bool:
        """Does a true row name this id itself (not just its file)?"""
        for row in self.rows:
            if not self.true(row):
                continue
            if row.get("kind") == "renamed":
                if name in (row.get("from"), row.get("to")):
                    return True
            elif row.get("test") == name:
                return True
        return False

    def is_dropped(self, name: str) -> bool:
        """Does a true `dropped` row name this item, or the file of this id?"""
        path = name.split("::", 1)[0]
        for row in self.rows:
            if row.get("kind") != "dropped" or not self.true(row):
                continue
            if row.get("test") in (name, path):
                return True
        return False

    def kinds(self, name: str) -> Tuple[set, bool]:
        """(the kinds of the true rows that name this item, whether a true rename moved it)."""
        is_id = _is_id(name)
        path = name.split("::", 1)[0] if is_id else name
        older = self.back(name) if is_id else name
        kinds, rename = set(), False
        for row in self.rows:
            if not self.true(row):
                continue
            if row.get("kind") == "renamed":
                old, new = row["from"], row["to"]
                if is_id:
                    if name in (old, new):
                        rename = True
                    elif not _is_id(old) and not _is_id(new) and path in (old, new):
                        steps = self.step_of(row)
                        if any(self._paired(one, old, new, name) for one in steps):
                            rename = True
                elif name in (old, new) and not _is_id(old) and not _is_id(new):
                    rename = True
                continue
            test = row.get("test")
            if test == name or (older != name and test == older):
                kinds.add(row["kind"])
            elif is_id and test == path and row["kind"] in FILE_KINDS:
                kinds.add(row["kind"])
            elif not is_id and test.startswith(name + "::") \
                    and row["kind"] in FILE_KINDS:
                kinds.add(row["kind"])
        return (kinds | {"renamed"}) if rename else kinds, rename

    def identical(self, old: str, new: str) -> bool:
        """Did one step move `old` to `new` with the same bytes and mode?"""
        for step in self.step_list:
            for pair in step.get("renamed") or []:
                if list(pair) == [old, new]:
                    return True
        return False

    def rename_source(self, path: str) -> str:
        """The base path a true file move took into `path`, or ""."""
        for row in self.rows:
            if row.get("kind") == "renamed" and self.true(row) \
                    and row.get("to") == path and not _is_id(path):
                return row.get("from") or ""
        return ""

    def is_moved_edit(self, path: str) -> bool:
        """Is this file a move's `to` whose bytes differ from its `from`?"""
        source = self.rename_source(path)
        if not source:
            return False
        return self.base_files.get(source) != self.head_files.get(path)

    def names(self) -> List[Dict[str, Any]]:
        return list(self.rows)

    def false_rows(self) -> List[str]:
        """The items whose own row is not true for its step (ruling 1a)."""
        out: List[str] = []
        for row in self.rows:
            if not self.true(row):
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
                if row.get("kind") == "renamed" and self.true(row)]

    def late_names(self) -> List[str]:
        """The items a late declaration names, both sides of a rename."""
        out: List[str] = []
        for row in self.late:
            if row.get("kind") == "renamed":
                out.extend([row.get("from"), row.get("to")])
            else:
                out.append(row.get("test"))
        return [one for one in out if isinstance(one, str) and one]
