#!/usr/bin/env python3
"""The traceability report (plan 4.3 S11-inc R7/R11, plan 5 and 5.1).

Four tables, one report, and five counts -- **covered now**, **partly covered**,
**named not checked**, **pending on a step**, **gap** -- stated in the same line
as the verdict:

1. **Every in-scope lesson** of plan 1.1 and 1.2, with the AT ids section 5 gives
   it and the step that owns them.
2. **Every row of 5.1**, with its AT ids and step.
3. **The extra rows of section 5** (`R9`, `OM1-…`), which are rows like any other.
4. **The per-id #121 table** (R001-R116, AC01-AC28), each id with one disposition:
   an AT id, a 3.8 deferral, a D-11 drop, or the 2026-12-04 supersession.

Every AT id -- in a row or in a disposition -- is **resolved** through
`docs/traceability/at-registry.json`: a `built` entry carries the plan's sentence
cut into **parts**, and a `pending` entry must name a step that exists in plan
4.3. A part is one of three things, and the registry cannot make a part better
than it is:

* `remaining` names the step of plan 4.3 that still owes it -- nothing is shown;
* `named` gives a test that `unittest`'s own loader collects, and no more: the
  author saying a test shows the part is not evidence;
* `checked` is a named part plus `checked_by` = {`review`, `row`, `words`,
  `test_hash`}, where `review` names the independent review, `words` are ONE
  WHOLE ROW of it (or one whole record, in the second readers' files), `row`
  points at the line where those words stand, and `test_hash` is the sha256 of
  the named test's own source text. The row must name the part -- its own label,
  or the label a mapping line at the review's top translates to it -- be no
  heading, table header or separator, and carry an accepting verdict and a cut:
  PARTLY, PARTIAL, HOLLOW, CITATION, NOT PROVEN, DISAGREE and REFUSE never
  accept. If the test's source changes, the hash differs and the part falls back
  to `named` by itself.
* `read` is a row that passes every test above but names no cut: the reviewer
  read the clause and cut nothing. It is printed `read, not cut`, counted in the
  summary by its own number, and never counted as checked.

A part's `text` is a literal quote of the plan (whitespace and markdown emphasis
folded): a paraphrase is refused by name. A row reads **covered now** only when
every part of every AT it rests on is `checked`; **partly** when at least one
part is checked; **named, not checked** when tests are only named; **pending**
when nothing is. An `alias` takes the state of its target, and an alias cycle is
refused by its links. An id with no entry is a gap, and so is a disposition of
kind `at` whose ids do not resolve, a deferral, a drop or a supersession with no
source named.

`unittest`'s loader sees a skip written as a decorator, but not one raised in
`setUp`, `setUpClass`, `setUpModule` or the test body, and an
`expectedFailure` looks like a pass here. `--skipped-tests` takes the list of
test ids a run skipped (a JSON list or one id per line) and demotes any part
whose named test is on it to `named`, with a note naming the test.

The plan's sets are compared with the committed index
`docs/traceability/plan-trace-index.json` (its `source_revision` names the plan
revision and the sha256 of the document it was read from): a lesson or a row that
the plan no longer holds -- or one it holds that the index does not -- is a gap,
because the table must be re-read by a reviewed commit when the plan moves. The
contract's ids are compared with `docs/traceability/issue121-ids.json` the same
way.

The plan and the contract are read from the paths given on the command line, so
their text never enters this tree.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import re
import sys
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REQ_ID = re.compile(r"\b([A-Z][A-Z0-9]{1,4}-\d{1,2}[A-Za-z]?)\b")
PLAN_ID = re.compile(r"\b(P0-[abc])\b")
LESSON_ITEM = re.compile(r"^\d+\. \*\*#(\d+)\b")
LESSON_ROW = re.compile(r"^\| (\d+) \|")
OUT_OF_SCOPE = re.compile(r"^\| #(\d+)\b")
STEP_ROW = re.compile(r"^\| \*{0,2}([A-Za-z0-9][A-Za-z0-9-]*)\*{0,2} \|")
R_ID = re.compile(r"^R\d{3}$")
AC_ID = re.compile(r"^AC\d{2}$")
DEF = re.compile(r"^\s*(?:async )?def (\w+)\s*\(", re.M)
CLASS = re.compile(r"^class (\w+)\b", re.M)

COVERED, PARTLY, NAMED, PENDING, GAP = ("covered", "partly", "named",
                                        "pending", "gap")
CHECKED, SHOWN_NAMED, REMAINING = "checked", "named", "remaining"
#: S11f's second class: a part no test can hold, shown by a live run.
RECEIPT, VOID = "receipt", "void"
#: F-01: a quoted row that names no cut is a reading -- printed, never counted.
READ = "read"
#: The words of an accepting verdict, and the words that never accept one.
ACCEPTING = re.compile(r"\b(PROVEN|HOLDS|AGREE|ACCEPTED)\b")
REFUSING = re.compile(r"\b(PARTLY|PARTIAL|HOLLOW|CITATION|DISAGREE|REFUSE)\b"
                      r"|\bNOT PROVEN\b")
#: A row that records a change -- a cut, a plant, a mutation, an arrow.
CUT = re.compile(r"\b(cut|cuts|plant|plants|mutation|mutations|made|dropped|"
                 r"removed|disabled)\b|->|\u2192")
#: The cells of a table header; a row made only of these names no part.
HEADER_CELL = re.compile(r"^(part|parts|text|node|nodes|cut|plant|red|line|"
                         r"verdict|result|why|carrier|record|id|label)(\(s\))?$",
                         re.I)
#: A mapping line: "`X#n` is the registry's `Y#m`".
MAPPING = re.compile(r"`([^`]+#\d+)`\s+is the registry's\s+`([^`]+#\d+)`")
#: The file and line a `checked_by.row` points at.
ROW_LINE = re.compile(r"([A-Za-z0-9_.-]+\.md):(\d+)")


try:
    import traceability_receipt as receipt_module
except ImportError:                            # pragma: no cover - core on path
    from . import traceability_receipt as receipt_module  # type: ignore


class ReportRefused(RuntimeError):
    """An input the report refuses; `code` names why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class Row:
    key: str
    at_ids: List[str] = field(default_factory=list)
    step: str = ""
    state: str = ""
    detail: str = ""
    gaps: int = 0


@dataclass
class Report:
    lessons: List[Row] = field(default_factory=list)
    five_one: List[Row] = field(default_factory=list)
    extra: List[Row] = field(default_factory=list)
    issue121: List[Row] = field(default_factory=list)
    gaps: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    covered: int = 0
    partly: int = 0
    named: int = 0
    pending: int = 0
    receipts: int = 0
    void_receipts: List[str] = field(default_factory=list)
    pending_steps: Dict[str, int] = field(default_factory=dict)
    readings: List[str] = field(default_factory=list)

    @property
    def gap_count(self) -> int:
        return len(self.gaps)

    @property
    def ok(self) -> bool:
        return not self.gaps

    def summary(self) -> str:
        if self.gap_count:
            word = "GAPS"
        elif self.pending or self.partly or self.named:
            word = "NO GAPS, %d pending" % (self.pending + self.partly + self.named)
        else:
            word = "COMPLETE"
        head = ("%s: %d lesson row(s), %d row(s) of 5.1, %d extra row(s), %d "
                "#121 id(s) -- covered now %d, partly covered %d, named not "
                "checked %d, pending on a step %d, receipts %d (%d void), "
                "read not cut %d, gaps %d"
                % (word, len(self.lessons), len(self.five_one), len(self.extra),
                   len(self.issue121), self.covered, self.partly, self.named,
                   self.pending, self.receipts, len(self.void_receipts),
                   len(self.readings), self.gap_count))
        lines = [head]
        if self.pending_steps:
            lines.append("  pending: " + ", ".join(
                "%s %d" % (step, count) for step, count in
                sorted(self.pending_steps.items())))
        for gap in self.gaps:
            lines.append("  gap: %s" % gap)
        return "\n".join(lines)

    def brief(self) -> str:
        lines = ["# Traceability report", "",
                 "## Lessons (plan 1.1 and 1.2), with their AT", "",
                 "| lesson | AT id(s) | step | state |", "|---|---|---|---|"]
        for row in self.lessons:
            lines.append("| #%s | %s | %s | %s |"
                         % (row.key, ", ".join(row.at_ids) or "**none**",
                            row.step or "-", row.state or "-"))
        lines += ["", "## Plan 5.1 rows", "", "| row | AT id(s) | step | state |",
                  "|---|---|---|---|"]
        for row in self.five_one:
            lines.append("| %s | %s | %s | %s |"
                         % (row.key, ", ".join(row.at_ids) or "**none**",
                            row.step or "-", row.state or "-"))
        lines += ["", "## Extra rows of section 5", "", "| row | AT id(s) | step | state |",
                  "|---|---|---|---|"]
        for row in self.extra:
            lines.append("| %s | %s | %s | %s |"
                         % (row.key, ", ".join(row.at_ids) or "**none**",
                            row.step or "-", row.state or "-"))
        lines += ["", "## Per-id #121 table (R001-R116, AC01-AC28)", "",
                  "| id | disposition | where |", "|---|---|---|"]
        for row in self.issue121:
            lines.append("| %s | %s | %s |" % (row.key, row.state, row.detail))
        lines += ["", "## Counts", "",
                  "covered now **%d**, partly covered **%d**, named not checked "
                  "**%d**, pending on a step **%d**, read not cut **%d**, gaps "
                  "**%d**"
                  % (self.covered, self.partly, self.named, self.pending,
                     len(self.readings), self.gap_count)]
        if self.notes:
            lines += ["", "## Notes (a demotion says so, by name)"]
            lines += ["- %s" % note for note in self.notes]
        if self.gaps:
            lines += ["", "## Gaps (each one fails the report)"]
            lines += ["- %s" % gap for gap in self.gaps]
        return "\n".join(lines)


def _read(path, what) -> str:
    file = Path(path)
    if not file.is_file():
        raise ReportRefused(f"{what}_missing", str(file))
    try:
        return file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ReportRefused(f"{what}_unreadable",
                            f"{file}: {type(exc).__name__}") from None


def _load_json(path, what) -> Any:
    text = _read(path, what)
    try:
        return json.loads(text)
    except ValueError:
        raise ReportRefused(f"{what}_unreadable", f"{path}: not JSON") from None


def _section(text: str, start: str, stop: str) -> List[str]:
    out, inside = [], False
    for line in text.splitlines():
        if re.match(start, line):
            inside = True
            continue
        if inside and re.match(stop, line):
            break
        if inside:
            out.append(line)
    return out


def _cells(line: str) -> List[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _is_separator(cells: Sequence[str]) -> bool:
    return bool(cells) and all(set(cell) <= set("-: ") for cell in cells)


def req_ids(text: str, was_ids: Optional[Dict[str, str]] = None) -> List[str]:
    # "X (was Y)" is one requirement whose id was Y, but only for the rows the
    # registry names in `was_ids`: the form is not a general rule.
    key = (text or "").strip()
    if was_ids and key in was_ids:
        return [was_ids[key]]
    found = []
    for match in REQ_ID.findall(text or "") + PLAN_ID.findall(text or ""):
        if match not in found:
            found.append(match)
    return found


def parse_steps(text: str) -> List[str]:
    """The step ids of plan 4.3's table (the first column of its rows)."""
    steps = []
    for line in _section(text, r"^### 4\.3 Steps", r"^### 4\.3a"):
        match = STEP_ROW.match(line)
        if not match:
            continue
        step = match.group(1)
        if step in ("Step", "S2-IF", "Step--"):
            continue
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", step):
            steps.append(step)
    if not steps:
        raise ReportRefused("plan_unreadable", "no step row of 4.3 was found")
    return steps


def parse_lessons(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in _section(text, r"^### 1\.1", r"^### 1\.2"):
        match = LESSON_ITEM.match(line)
        if match:
            out[match.group(1)] = "1.1"
    for line in _section(text, r"^### 1\.2", r"^### 1\.3"):
        match = LESSON_ROW.match(line)
        if match:
            out[match.group(1)] = "1.2"
    if not out:
        raise ReportRefused("plan_unreadable", "no lesson of 1.1 or 1.2 was found")
    for line in _section(text, r"^### 1\.4", r"^## 2\."):
        match = OUT_OF_SCOPE.match(line)
        if match:
            out.pop(match.group(1), None)
    return out


def parse_section5(text: str,
                   was_ids: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    rows = []
    for line in _section(text, r"^## 5\. ", r"^### 5\.1"):
        if not line.startswith("|") or line.startswith("| # |"):
            continue
        cells = _cells(line)
        if len(cells) < 4 or _is_separator(cells):
            continue
        rows.append({"key": cells[0], "ids": req_ids(cells[1], was_ids),
                     "step": cells[2], "at": cells[3]})
    if not rows:
        raise ReportRefused("plan_unreadable", "section 5 holds no row")
    return rows


def parse_section51(text: str,
                    was_ids: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    rows = []
    for line in _section(text, r"^### 5\.1", r"^### 5\.2"):
        if not line.startswith("|") or line.startswith("| Source |"):
            continue
        cells = _cells(line)
        if len(cells) < 4 or _is_separator(cells):
            continue
        ids = req_ids(cells[1], was_ids) or [cells[1]]
        rows.append({"key": "%s / %s" % (cells[0], cells[1]), "ids": ids,
                     "step": cells[2], "at": cells[3]})
    if not rows:
        raise ReportRefused("plan_unreadable", "section 5.1 holds no row")
    return rows


def parse_contract(text: str) -> Dict[str, List[str]]:
    req, ac = [], []
    in_req = in_ac = False
    for line in text.splitlines():
        if line.startswith("| ID | Lines | Heading"):
            in_req, in_ac = True, False
            continue
        if line.startswith("| AC | Lines |"):
            in_req, in_ac = False, True
            continue
        if not line.startswith("|"):
            continue
        cells = _cells(line)
        if not cells:
            continue
        if in_req and R_ID.match(cells[0]):
            req.append(cells[0])
        elif in_ac and AC_ID.match(cells[0]):
            ac.append(cells[0])
    if not req or not ac:
        raise ReportRefused("contract_unreadable", "no R0nn or ACnn row was found")
    return {"req": req, "ac": ac}


def _expand(spec: str) -> List[str]:
    """`R001`; `R001-R010`; `AC01-AC05`; `AC01-05`. Anything else is one id."""
    spec = spec.strip()
    match = re.fullmatch(r"([A-Z]*)(\d+)(?:-([A-Z]*)(\d+))?", spec)
    if not match:
        return [spec]
    prefix, start, other_prefix, end = match.groups()
    if end is None:
        return [spec]
    other_prefix = other_prefix or prefix
    if other_prefix != prefix:
        return [spec]
    low, high = int(start), int(end)
    if low > high:
        return [spec]
    width = max(len(start), len(end))
    return ["%s%s" % (prefix, str(number).zfill(width))
            for number in range(low, high + 1)]


def load_dispositions(path) -> Dict[str, Dict[str, Any]]:
    data = _load_json(path, "dispositions")
    if not isinstance(data, dict) or not isinstance(data.get("dispositions"), list):
        raise ReportRefused("dispositions_invalid",
                            "the file is not {\"dispositions\": [...]}")
    out: Dict[str, Dict[str, Any]] = {}
    for row in data["dispositions"]:
        if not isinstance(row, dict) or not row.get("ids"):
            raise ReportRefused("dispositions_invalid", "a row has no ids")
        kind = row.get("kind")
        if kind not in ("at", "deferral", "drop", "superseded", "gap",
                        "receipt"):
            raise ReportRefused("dispositions_invalid", f"{row['ids']}: kind {kind!r}")
        if kind == "receipt":
            # S11f's second class: a test one CI unit cannot hold, with its run,
            # the revision it ran on and the later changes that void it. A
            # receipt that names none of them is not a receipt (one rule, in
            # `core/traceability_receipt.py`, shared with the AT parts).
            missing = receipt_module.problems(row)
            if missing:
                raise ReportRefused(
                    "dispositions_invalid",
                    f"{row['ids']}: a receipt needs {missing[0]!r}")
        for key in row["ids"].split(","):
            for one in _expand(key):
                if one in out:
                    raise ReportRefused("disposition_duplicate", one)
                out[one] = row
    return out


def receipt_standing(row, changed_since=None):
    """(True, why) when a receipt is void: a name it gives changed, or unknown."""
    return receipt_module.standing(row, changed_since)


def _receipt_detail(row):
    """A receipt's one line: what ran, on which revision, and what voids it."""
    if row.get("kind") != "receipt":
        return ""
    return receipt_module.detail(row)


def load_registry(path) -> Dict[str, Any]:
    data = _load_json(path, "registry")
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ReportRefused("registry_invalid", "the file is not {\"entries\": {}}")
    was_ids = data.get("was_ids") or {}
    if not isinstance(was_ids, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in was_ids.items()):
        raise ReportRefused("registry_invalid", "was_ids is not {cell: id}")
    return data


def load_skipped(path) -> List[str]:
    """The test ids a run skipped: a JSON list or one id per line."""
    if path is None:
        return []
    text = _read(path, "skipped")
    stripped = text.strip()
    if stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except ValueError:
            raise ReportRefused("skipped_invalid", "not JSON") from None
    else:
        data = [line.strip() for line in stripped.splitlines() if line.strip()]
    if not isinstance(data, list) or not all(isinstance(one, str) for one in data):
        raise ReportRefused("skipped_invalid", "the list is not one id per entry")
    return data


def _module_for(root: Path, path_text: str) -> Tuple[Optional[Any], Optional[str]]:
    """The module a cited test file defines, loaded from that exact file."""
    path = root / path_text
    if path.suffix != ".py":
        return None, "%s: not a Python test file" % path_text
    if not path.is_file():
        return None, "%s: no such file" % path_text
    name = path.stem
    directory = str(path.parent)
    previous = sys.modules.get(name)
    added = directory not in sys.path
    if added:
        sys.path.insert(0, directory)
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            return None, "%s: cannot be loaded" % path_text
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    except (Exception, SystemExit) as exc:  # a bad import is a refusal
        return None, "%s: cannot be imported (%s)" % (path_text, type(exc).__name__)
    finally:
        if added:
            try:
                sys.path.remove(directory)
            except ValueError:
                pass
        if previous is not None:
            sys.modules[name] = previous
        else:
            sys.modules.pop(name, None)
    return module, None


def _flatten(suite) -> List[Any]:
    out = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            out.extend(_flatten(item))
        else:
            out.append(item)
    return out


def _count(suite) -> int:
    return len(_flatten(suite))


def _skipped(suite) -> Optional[Tuple[str, str]]:
    """The first test the loader would skip, by id and reason (as unittest sees it)."""
    for test in _flatten(suite):
        cls = type(test)
        method = getattr(test, getattr(test, "_testMethodName", ""), None)
        if getattr(cls, "__unittest_skip__", False):
            return (test.id(), str(getattr(cls, "__unittest_skip_why__", "")))
        if getattr(method, "__unittest_skip__", False):
            return (test.id(), str(getattr(method, "__unittest_skip_why__", "")))
    return None


def _resolve_test(ref: str, root: Path) -> Optional[str]:
    """None when the loader really loads this test and it is not skipped."""
    path_text, _, name = ref.partition("::")
    module, problem = _module_for(root, path_text)
    if problem:
        return problem
    loader = unittest.TestLoader()
    parts = [part for part in name.split(".") if part]
    if not parts:
        suite = loader.loadTestsFromModule(module)
        if not _count(suite):
            return "%s: holds no test function" % path_text
    elif len(parts) == 1:
        owner = getattr(module, parts[0], None)
        if not (isinstance(owner, type) and issubclass(owner, unittest.TestCase)):
            return "%s: no class or function %s" % (path_text, parts[0])
        suite = loader.loadTestsFromTestCase(owner)
        if not _count(suite):
            return "%s: %s holds no test" % (path_text, parts[0])
    else:
        owner = getattr(module, parts[0], None)
        if not (isinstance(owner, type) and issubclass(owner, unittest.TestCase)):
            return "%s: no class %s" % (path_text, parts[0])
        if not callable(getattr(owner, parts[1], None)):
            return "%s: %s has no method %s" % (path_text, parts[0], parts[1])
        suite = unittest.TestSuite(
            [test for test in _flatten(loader.loadTestsFromTestCase(owner))
             if getattr(test, "_testMethodName", "") == parts[1]])
    skipped = _skipped(suite)
    if skipped:
        return "%s: %s is skipped (%s)" % (path_text, skipped[0], skipped[1])
    return None


def _folded(text: str) -> str:
    """The plan's text with whitespace and markdown emphasis folded away."""
    out = "".join(ch for ch in (text or "") if ch not in "*`")
    return " ".join(out.split())


IMPORT = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w.]*))",
                   re.M)


def _normal(text: str) -> bytes:
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def test_source_hash(ref: str, root) -> str:
    """sha256 of the whole test file and the core modules it imports from."""
    path_text, _, name = ref.partition("::")
    path = Path(root) / path_text
    if not path.is_file():
        raise ReportRefused("test_unreadable", "%s: no such file" % path_text)
    module, problem = _module_for(Path(root), path_text)
    if problem:
        raise ReportRefused("test_unreadable", "%s: %s" % (ref, problem))
    target = module
    for part in [one for one in name.split(".") if one]:
        target = getattr(target, part, None)
        if target is None:
            raise ReportRefused("test_unreadable", "%s: not found" % ref)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ReportRefused("test_unreadable",
                            "%s: %s" % (path_text, type(exc).__name__)) from None
    payload = [path_text.encode("utf-8"), _normal(text)]
    for left, right in IMPORT.findall(text):
        for one in (left or right).split(".")[:1]:
            other = Path(root) / "core" / ("%s.py" % one)
            if other.is_file():
                payload.append(str(other.relative_to(root)).replace("\\", "/")
                               .encode("utf-8"))
                payload.append(_normal(other.read_text(encoding="utf-8",
                                                       errors="replace")))
    return hashlib.sha256(b"".join(payload)).hexdigest()


def _tail(text: str) -> str:
    parts = [one for one in str(text).replace("::", ".").split(".") if one]
    return ".".join(parts[-2:])


SKIP_ID = re.compile(r"^[A-Za-z_][\w]*(?:\.[A-Za-z_]\w*)*$")
SKIP_PRINTED = re.compile(r"^(?:(?P<name>[\w.]+)\s+)?\((?P<where>[^)]+)\)$")


def _skip_target(item: str):
    """(name, location) as unittest prints it, (id, "") for a plain id, None otherwise."""
    item = item.strip()
    match = re.search(r"\s*\[[^\]]*\]\s*$", item)   # a skipped subTest's message
    if match:
        item = item[:match.start()].strip()
    match = SKIP_PRINTED.match(item)
    if match:
        return (match.group("name") or "").strip(), match.group("where").strip()
    if SKIP_ID.match(item):
        return item, ""
    return None


def _module_names(path_text: str) -> List[str]:
    """The test file's own dotted path and its tail: core.tests.test_x, test_x."""
    dotted = path_text.replace("\\", "/").replace("/", ".")
    dotted = dotted[:-3] if dotted.endswith(".py") else dotted
    tail = dotted.rsplit(".", 1)[-1]
    return [dotted] if tail == dotted else [dotted, tail]


def _is_skipped(ref_name: str, path_text: str, skipped: Sequence[str]) -> bool:
    """What unittest prints, and dotted ids; a bare method name matches no class."""
    if not skipped:
        return False
    modules = _module_names(path_text)
    parts = [one for one in ref_name.split(".") if one]
    if len(parts) > 1:
        klass, method = parts[-2], parts[-1]
    elif parts:
        klass, method = parts[-1], ""      # the ref names a class
    else:
        klass, method = "", ""
    locations = list(modules)
    if klass:
        locations += ["%s.%s" % (one, klass) for one in modules]
        if method:
            locations += ["%s.%s.%s" % (one, klass, method) for one in modules]
    for item in skipped:
        target = _skip_target(str(item))
        if target is None:
            raise ReportRefused("skipped_invalid",
                                "%r is not a test, class or module" % item)
        name, where = target
        if not where:            # a plain dotted id is the location itself
            name, where = "", name
        if where not in locations:
            continue
        if name in ("", "setUpClass", "setUpModule", method):
            return True
        if where.endswith("." + name):
            return True
    return False


def _review_file(reviews: Optional[Path], review: str) -> Optional[Path]:
    """The review's own file, beside the registry: reviews/<id>.md."""
    if reviews is None:
        return None
    name = review.rstrip("/").rsplit("/", 1)[-1]
    name = name.rsplit(".", 1)[0] if name.endswith(".md") else name
    for candidate in (name, name.replace("#", "-")):
        path = reviews / ("%s.md" % candidate)
        if path.is_file():
            return path
    return None


def _quote_block(held: str, words: str):
    """(line number, block, kind) of the whole row or record the words are.

    A row is one line; a record is the text between two headings (the second
    readers' files). The words must BE that block, not merely stand in it.
    """
    target = words.strip()
    lines = held.splitlines()
    for number, line in enumerate(lines, 1):
        if line.strip() == target:
            return number, line.strip(), "row"
    headings = [i for i, line in enumerate(lines) if line.startswith("#")]
    for pos, start in enumerate(headings):
        end = headings[pos + 1] if pos + 1 < len(headings) else len(lines)
        chunk = lines[start + 1:end]
        lead = 0
        while lead < len(chunk) and not chunk[lead].strip():
            lead += 1
        while chunk and not chunk[-1].strip():
            chunk = chunk[:-1]
        block = chr(10).join(chunk).strip()
        if block and block == target:
            return start + 2 + lead, block, "record"
    return None, None, "not one whole row or record"


ID_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]*#\d+")
#: "no cut", "names no cut", "not cut" say the opposite of a cut.
NEGATED_CUT = re.compile(r"\b(?:names?\s+)?(?:no|not)\s+cut(?:\s+was)?"
                         r"(?:\s+made)?\b", re.I)
OWN_NUMBERING = re.compile(r"registry's own", re.I)


def _cells(block: str):
    return [cell.strip() for cell in block.strip().strip("|").split("|")]


def _cut_column(held: str, number: int, cells=None):
    """The cut column's index in the table this row belongs to, or None.

    The header is the last `|` line above the row that the next line underlines
    with a separator; a table with no such line, or a header naming no cut
    column, has none -- unless the row has the six cells of this family's
    headerless tables (`id | text | node | cut | red | verdict`), whose fourth
    cell is the cut.
    """
    lines = held.splitlines()
    for i in range(number - 2, -1, -1):
        line = lines[i]
        if not line.lstrip().startswith("|"):
            break
        under = lines[i + 1] if i + 1 < len(lines) else ""
        marks = set(under.strip().strip("|").replace("|", "").strip())
        if marks and marks <= set("-: "):
            for index, cell in enumerate(_cells(line)):
                if "cut" in cell.lower():
                    return index
            return None
    if cells is not None and len(cells) == 6:
        return 3
    return None


def _own_label(block: str, kind: str):
    """The label the block gives itself: a row's first id-bearing cell, a
    record's `part:` line. None when it gives none."""
    if kind == "record":
        for line in block.splitlines():
            text = line.strip().lstrip("-*> ").strip()
            if text.lower().startswith("part:"):
                found = ID_TOKEN.search(text[len("part:"):])
                return found.group(0).strip() if found else None
        return None
    if block.lstrip().startswith("|"):
        for cell in _cells(block):
            cleaned = re.sub(r"^\**\s*part\s*\**", "", cell, flags=re.I)
            cleaned = re.sub(r"^`?\s*\d+\s*`?[.)]?\s*", "", cleaned)
            found = ID_TOKEN.search(cleaned.replace("`", "").replace("*", ""))
            if found:
                return found.group(0).strip()
    return None


def _mapping(held: str):
    """(label -> registry id, the file states its own numbering) from its top."""
    pairs = {}
    stated = False
    for line in held.splitlines()[:6]:
        if line.strip().startswith("Registry numbering"):
            for left, right in MAPPING.findall(line):
                pairs[left.strip()] = right.strip()
        elif OWN_NUMBERING.search(line):
            stated = True
    return pairs, stated


def _verdict_cell(block: str, kind: str):
    """The row's verdict cell: a record's `verdict:` line, a table row's last
    cell holding a verdict word, or a prose block's last such line."""
    if kind == "record":
        for line in block.splitlines():
            text = line.strip().lstrip("-*> ").strip()
            if text.lower().startswith("verdict:"):
                return text
        return ""
    if block.lstrip().startswith("|"):
        hits = [cell for cell in _cells(block)
                if ACCEPTING.search(cell) or REFUSING.search(cell)]
        return hits[-1] if hits else ""
    for line in reversed([one for one in block.splitlines() if one.strip()]):
        if ACCEPTING.search(line) or REFUSING.search(line):
            return line
    return ""


def _quote_state(held: str, words: str, part_id: str, row: str, review: str):
    """(state, why) for a quoted words: F-01's rule, in one place.

    checked -- one whole row or record, whose own label (a row's first
    id-bearing cell, a record's `part:` line) is this part; in a file with a
    mapping line only the mapped labels count; no heading, header or separator;
    its pointer at the line where the words stand; an accepting verdict in the
    verdict cell and a cut named;
    read -- the same, but the row names no cut, or it is a second reader's
    record (nobody ran it);
    None -- refused, and `why` says which test failed.
    """
    number, block, kind = _quote_block(held, words)
    if number is None:
        return None, "the words are not one whole row or record of the review"
    if block.splitlines()[0].strip().startswith("#"):
        return None, "the words are a heading, not a row"
    if kind == "row":
        cells = _cells(block)
        if all((not cell) or set(cell) <= set("-: ") for cell in cells):
            return None, "the words are a table separator, not a row"
        if all((not cell) or HEADER_CELL.match(cell) for cell in cells):
            return None, "the words are a table header, not a row"
    label = _own_label(block, kind)
    pairs, stated = _mapping(held)
    if label is None:
        return None, "the row names no part: it gives no label of its own"
    if pairs:
        if pairs.get(label) != part_id:
            return None, "the row names another part: its own label is %s, which " \
                         "the mapping line does not translate to %s" \
                         % (label, part_id)
    elif label != part_id:
        return None, "the row names another part: its own label is %s" % label
    found = ROW_LINE.search(row)
    if found is None:
        return None, "the row pointer names no review line"
    names = {Path(review).name, Path(review).stem + ".md"}
    if found.group(1) not in names:
        return None, "the row pointer names another review (%s)" % found.group(1)
    if int(found.group(2)) != number:
        return None, "the row pointer says line %s; the words stand at line %d" \
                     % (found.group(2), number)
    verdict = _verdict_cell(block, kind)
    refusing = REFUSING.search(verdict)
    if refusing is not None:
        return None, "the row's verdict is not accepting (%r)" % refusing.group(0)
    if ACCEPTING.search(verdict) is None:
        return None, "the row's verdict cell carries no accepting verdict"
    if kind == "record" and Path(review).name.startswith("second-"):
        return READ, "a second reader's record is a reading: nobody ran it"
    column = _cut_column(held, number, _cells(block)) if kind == "row" else None
    if column is not None:
        cells = _cells(block)
        cell = cells[column] if len(cells) > column else ""
        plain = cell.strip().strip("`*_ ").strip(".").lower()
        if NEGATED_CUT.search(cell):
            plain = ""
        if plain and plain not in ("none", "-", "\u2014", "\u2013", "n/a",
                                   "not measured"):
            return CHECKED, None
        return READ, "the cut column says none or no cut: a reading, not a check"
    if CUT.search(NEGATED_CUT.sub(" ", block)) is None:
        return READ, "the row names no cut: a reading, not a check"
    return CHECKED, None


def _part_state(part, at_id: str, index: int, root: Path,
                plan_folded: str, steps: Sequence[str], skipped: Sequence[str],
                notes: List[str], gaps: List[str],
                row_text: str = "", reviews: Optional[Path] = None,
                receipts: Optional[List[Dict[str, Any]]] = None,
                changed_since=None) -> Optional[str]:
    """checked / named / receipt / void / remaining for one part; None refused."""
    if not isinstance(part, dict):
        gaps.append("%s part %d is not an object" % (at_id, index))
        return None
    text = part.get("text")
    if not isinstance(text, str) or not text.strip():
        gaps.append("%s part %d names no sentence of the plan" % (at_id, index))
        return None
    folded = _folded(text)
    if row_text:
        if min(len(folded), len(text.strip())) < 12 or not any(
                ch.isalpha() for ch in folded):
            gaps.append("%s part %d is too short to be a sentence of the plan: "
                        "%r" % (at_id, index, text))
            return None
        if folded not in row_text:
            gaps.append("%s part %d is not a quote of its own row: %r"
                        % (at_id, index, text[:70]))
            return None
    if part.get("receipt") is not None:
        # S11f: a part a test cannot hold, shown by a live run. The receipt is
        # the same one the per-id table takes (`core/traceability_receipt.py`):
        # what ran, the step, the revision, and the changes that void it.
        receipt = part.get("receipt")
        part_id = "%s#%d" % (at_id, index)
        if not isinstance(receipt, dict):
            gaps.append("%s: the receipt is not an object" % part_id)
            return None
        missing = receipt_module.problems(receipt)
        if missing:
            gaps.append("%s: a receipt needs %s" % (part_id,
                                                    ", ".join(missing)))
            return None
        void, why = receipt_module.standing(receipt, changed_since)
        if receipts is not None:
            receipts.append({"part": part_id,
                             "state": VOID if void else RECEIPT,
                             "why": why, "receipt": receipt})
        if void:
            notes.append("%s: the receipt is VOID now -- %s" % (part_id, why))
            return VOID
        notes.append("%s: shown by a receipt, not a test -- %s"
                     % (part_id, receipt_module.detail(receipt)))
        return RECEIPT
    step = part.get("remaining")
    refs = part.get("test")
    refs = [refs] if isinstance(refs, str) else list(refs or [])
    if not refs and not step:
        gaps.append("%s part %d names neither a test nor the step that brings it"
                    % (at_id, index))
        return None
    if step:
        if str(step) not in steps:
            gaps.append("%s part %d is remaining on %r, which is not a step of "
                        "plan 4.3" % (at_id, index, step))
            return None
        return REMAINING
    refused = False
    for ref in refs:
        problem = _resolve_test(str(ref), root)
        if problem:
            gaps.append("%s part %d: %s" % (at_id, index, problem))
            refused = True
    if refused:
        return None
    checked_by = part.get("checked_by")
    if not checked_by:
        return SHOWN_NAMED
    if not isinstance(checked_by, dict) or not str(
            checked_by.get("review") or "").strip():
        notes.append("%s part %d: a test is named and no review confirms it -- "
                     "named, not checked" % (at_id, index))
        return SHOWN_NAMED
    review = str(checked_by.get("review") or "")
    words = str(checked_by.get("words") or "").strip()
    row = str(checked_by.get("row") or "").strip()
    findings = _review_file(reviews, review)
    if findings is None and not review.startswith("http"):
        notes.append("%s part %d: the review %r names no review file beside the "
                     "registry -- named, not checked" % (at_id, index, review))
        return SHOWN_NAMED
    if not row:
        notes.append("%s part %d: the review's row is absent -- named, not checked"
                     % (at_id, index))
        return SHOWN_NAMED
    if not words:
        notes.append("%s part %d: the review's own words are absent -- named, not "
                     "checked" % (at_id, index))
        return SHOWN_NAMED
    part_id = "%s#%d" % (at_id, index)
    held = findings.read_text(encoding="utf-8", errors="replace") \
        if findings is not None else ""
    if findings is None:
        notes.append("%s part %d: no review file holds %r and %s -- named, not "
                     "checked" % (at_id, index, words[:40], part_id))
        return SHOWN_NAMED
    quoted, why = _quote_state(held, words, part_id, row, review)
    if quoted is None:
        notes.append("%s part %d: %s -- named, not checked"
                     % (at_id, index, why))
        return SHOWN_NAMED
    if quoted == READ:
        notes.append("%s part %d: %s -- read, not cut" % (at_id, index, why))
        return READ
    recorded = checked_by.get("test_hash")
    try:
        live = [test_source_hash(str(ref), root) for ref in refs]
    except ReportRefused as exc:
        gaps.append("%s part %d: %s" % (at_id, index, exc))
        return None
    if isinstance(recorded, str) or recorded is None:
        recorded = [recorded] * len(live)
    if not isinstance(recorded, list) or len(recorded) != len(live) or \
            any(one != two for one, two in zip(recorded, live)):
        notes.append("%s part %d: the test's source changed since the review, or "
                     "no hash was recorded -- named, not checked" % (at_id, index))
        return SHOWN_NAMED
    skipped_refs = [str(ref) for ref in refs
                    if _is_skipped(str(ref).partition("::")[2],
                                   str(ref).partition("::")[0], skipped)]
    if skipped_refs:
        notes.append("%s part %d: the run skipped %s -- named, not checked"
                     % (at_id, index, ", ".join(skipped_refs)))
        return SHOWN_NAMED
    return CHECKED


def _registry_row(at_id: str, registry: Dict[str, Dict[str, Any]], root: Path,
                  steps: Sequence[str], gaps: List[str],
                  pending_steps: Dict[str, int], plan_folded: str = "",
                  skipped: Sequence[str] = (), notes: Optional[List[str]] = None,
                  resolve=None, seen: Sequence[str] = (),
                  row_texts: Optional[Dict[str, str]] = None,
                  reviews: Optional[Path] = None,
                  receipts: Optional[List[Dict[str, Any]]] = None,
                  changed_since=None, readings: Optional[List[str]] = None) -> Row:
    entry = registry.get(at_id)
    row = Row(key=at_id, at_ids=[at_id])
    if entry is None:
        row.state = GAP
        gaps.append("%s has no entry in the AT registry" % at_id)
        return row
    row.step = str(entry.get("step") or "")
    status = entry.get("status")
    if entry.get("receipt") is not None and status in (None, "pending"):
        receipt = entry.get("receipt")
        if not isinstance(receipt, dict):
            gaps.append("%s: the receipt is not an object" % at_id)
            row.state = GAP
            return row
        missing = receipt_module.problems(receipt)
        if missing:
            gaps.append("%s: a receipt needs %s" % (at_id, ", ".join(missing)))
            row.state = GAP
            return row
        void, why = receipt_module.standing(receipt, changed_since)
        if receipts is not None:
            receipts.append({"part": at_id,
                             "state": VOID if void else RECEIPT,
                             "why": why, "receipt": receipt})
        if void:
            notes = notes if notes is not None else []
            notes.append("%s: the receipt is VOID now -- %s" % (at_id, why))
            row.state = VOID
            return row
        notes = notes if notes is not None else []
        notes.append("%s: shown by a receipt, not a test -- %s"
                     % (at_id, receipt_module.detail(receipt)))
        row.state = RECEIPT
        return row
    if status == "pending":
        row.state = PENDING
        names = [part.strip() for part in row.step.split(",") if part.strip()]
        if not names:
            gaps.append("%s is pending but names no step" % at_id)
            row.state = GAP
            return row
        for name in names:
            if name not in steps:
                gaps.append("%s is pending on %r, which is not a step of plan 4.3"
                            % (at_id, name))
                row.state = GAP
            else:
                pending_steps[name] = pending_steps.get(name, 0) + 1
        return row
    if status == "alias":
        target = entry.get("of")
        if not target or target not in registry:
            gaps.append("%s is an alias of %r, which the registry does not hold"
                        % (at_id, target))
            row.state = GAP
        elif target in seen:
            gaps.append("%s: an alias cycle %s" % (at_id, " -> ".join(
                tuple(seen) + (target,))))
            row.state = GAP
        else:
            chain = tuple(seen) + (at_id,)
            other = resolve(target) if resolve else _registry_row(
                target, registry, root, steps, gaps, pending_steps, plan_folded,
                skipped, notes or [], None, chain)
            # an alias takes the state of what it points to, never a better one
            row.state = other.state
            row.step = other.step or row.step
            row.detail = other.detail
        return row
    if status != "built":
        gaps.append("%s has status %r" % (at_id, status))
        row.state = GAP
        return row
    parts = entry.get("parts")
    if not isinstance(parts, list) or not parts:
        gaps.append("%s is built but lists no parts of the plan's sentence" % at_id)
        row.state = GAP
        return row
    if not plan_folded:
        notes = notes if notes is not None else []
        notes.append("%s: no plan text supplied, so the quote check did not run"
                     % at_id)
    if row_texts is None:
        own = plan_folded
    else:
        rows = entry.get("rows") or []
        if not isinstance(rows, list) or not rows:
            gaps.append("%s is built but names no plan row to quote" % at_id)
            row.state = GAP
            return row
        own = " ".join(_folded(row_texts.get(str(one), "")) for one in rows)
        if not own.strip():
            gaps.append("%s names row(s) %s, which the plan does not hold"
                        % (at_id, ", ".join(str(one) for one in rows)))
            row.state = GAP
            return row
    states: List[str] = []
    remaining: List[str] = []
    for index, part in enumerate(parts, 1):
        state = _part_state(part, at_id, index, root, plan_folded, steps,
                            skipped, notes if notes is not None else [], gaps,
                            own, reviews, receipts=receipts,
                            changed_since=changed_since)
        if state is None:
            row.state = GAP
            continue
        states.append(state)
        if state == READ and readings is not None:
            readings.append("%s#%d" % (at_id, index))
        if state == REMAINING and part.get("remaining"):
            remaining.append(str(part["remaining"]))
    if row.state == GAP:
        return row
    if states and all(state == CHECKED for state in states):
        row.state = COVERED
    elif any(state == CHECKED for state in states):
        row.state = PARTLY
    elif any(state == RECEIPT for state in states):
        # a live receipt is evidence, never a test: a row shown only by one is
        # partly covered, and the note names the receipt
        row.state = PARTLY
    elif any(state in (SHOWN_NAMED, READ) for state in states):
        row.state = NAMED
    else:
        row.state = PENDING
    row.detail = "; ".join(dict.fromkeys(remaining))
    return row


def _detail_of(at_ids: Sequence[str], resolve) -> str:
    """What the partly-covered AT ids leave to a later step, joined."""
    out = []
    for at_id in at_ids:
        detail = resolve(at_id).detail
        if detail and detail not in out:
            out.append(detail)
    return "; ".join(out)


def _state_of(at_ids: Sequence[str], resolve) -> str:
    """covered / partly / named / pending / gap for one row's AT ids."""
    states = [resolve(at_id).state for at_id in at_ids]
    if GAP in states:
        return GAP
    if states and all(state == COVERED for state in states):
        return COVERED
    if COVERED in states or PARTLY in states:
        return PARTLY
    if NAMED in states:
        return NAMED
    return PENDING


def check(*, plan, contract, registry, dispositions, root, id_index=None,
          trace_index=None, skipped=None, changed_since=None) -> Report:
    """Build the report; every gap it names fails it."""
    plan_text = _read(plan, "plan")
    plan_folded = _folded(plan_text)
    registry_file = load_registry(registry)
    registry_data = registry_file["entries"]
    was_ids = registry_file.get("was_ids") or {}
    disposition_data = load_dispositions(dispositions)
    skipped_ids = load_skipped(skipped)
    root_path = Path(root)
    steps = parse_steps(plan_text)

    lessons = parse_lessons(plan_text)
    section5 = parse_section5(plan_text, was_ids)
    section51 = parse_section51(plan_text, was_ids)
    row_texts: Dict[str, str] = {}
    for row in section5 + section51:
        key = str(row["key"])
        row_texts[key] = (row_texts[key] + " " + row["at"]
                          if key in row_texts else row["at"])
    # a part may also quote the 4.3 row of the step that owns it: "step:<id>"
    for line in _section(plan_text, r"^### 4\.3 Steps", r"^### 4\.3a"):
        match = STEP_ROW.match(line)
        if match and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", match.group(1)):
            row_texts.setdefault("step:%s" % match.group(1), line)
    report = Report()

    numeric: Dict[str, Dict[str, Any]] = {}
    extra_rows: List[Dict[str, Any]] = []
    for row in section5:
        if re.fullmatch(r"\d+", row["key"]):
            if row["key"] not in lessons:
                report.gaps.append("plan section 5 row #%s names no lesson of 1.1, "
                                   "1.2 or 1.4" % row["key"])
            if row["key"] in numeric:
                report.gaps.append("plan section 5 holds lesson #%s twice"
                                   % row["key"])
                continue
            numeric.setdefault(row["key"], row)
        else:
            extra_rows.append(row)

    resolved: Dict[str, Row] = {}
    #: every receipt the registry enters (a part, or a pending AT), with its
    #: standing: counted in one place, so "receipts" and "voided" are one list
    part_receipts: List[Dict[str, Any]] = []
    stack: List[str] = []

    def resolve(at_id: str) -> Row:
        if at_id in resolved:
            return resolved[at_id]
        if at_id in stack:
            row = Row(key=at_id, state=GAP)
            report.gaps.append("%s: an alias cycle %s"
                               % (stack[-1], " -> ".join(stack + [at_id])))
            return row
        stack.append(at_id)
        try:
            resolved[at_id] = _registry_row(
                at_id, registry_data, root_path, steps, report.gaps,
                report.pending_steps, plan_folded, skipped_ids, report.notes,
                resolve=lambda one: resolve(one), seen=tuple(stack),
                row_texts=row_texts,
                reviews=Path(registry).parent / "reviews",
                receipts=part_receipts, changed_since=changed_since,
                readings=report.readings)
        finally:
            stack.pop()
        return resolved[at_id]

    for lesson in sorted(lessons, key=int):
        row = numeric.get(lesson)
        entry = Row(key=lesson)
        if row is None:
            entry.state = GAP
            report.gaps.append("lesson #%s has no row in section 5: a missing AT "
                               "is not skipped" % lesson)
            report.lessons.append(entry)
            continue
        entry.at_ids, entry.step = row["ids"], row["step"]
        if not entry.at_ids:
            entry.state = GAP
            report.gaps.append("lesson #%s names no AT id" % lesson)
        elif not entry.step.strip():
            entry.state = GAP
            report.gaps.append("lesson #%s names no step" % lesson)
        else:
            entry.state = _state_of(entry.at_ids, resolve)
            if entry.state == PARTLY:
                entry.detail = _detail_of(entry.at_ids, resolve)
        report.lessons.append(entry)

    for row in extra_rows:
        key = row["key"]
        entry = Row(key=key, at_ids=row["ids"], step=row["step"])
        if not entry.at_ids:
            entry.state = GAP
            report.gaps.append("section 5 row %s names no AT id" % key)
        elif not entry.step.strip():
            entry.state = GAP
            report.gaps.append("section 5 row %s names no step" % key)
        else:
            entry.state = _state_of(entry.at_ids, resolve)
            if entry.state == PARTLY:
                entry.detail = _detail_of(entry.at_ids, resolve)
        report.extra.append(entry)

    for row in section51:
        entry = Row(key=row["key"], at_ids=row["ids"], step=row["step"])
        if not entry.at_ids:
            entry.state = GAP
            report.gaps.append("5.1 row %s names no AT id" % row["key"])
        elif not entry.step.strip():
            entry.state = GAP
            report.gaps.append("5.1 row %s names no step" % row["key"])
        else:
            entry.state = _state_of(entry.at_ids, resolve)
            if entry.state == PARTLY:
                entry.detail = _detail_of(entry.at_ids, resolve)
        report.five_one.append(entry)

    # The plan's sets against the committed index: a removed lesson or row fails.
    if trace_index is not None:
        index = _load_json(trace_index, "trace_index")
        expected_lessons = [str(item) for item in index.get("lessons") or []]
        expected_extra = [str(item) for item in index.get("extra_rows") or []]
        expected_51 = [str(item) for item in index.get("five_one") or []]
        source = index.get("source_revision") or {}
        if not source.get("plan_sha256") or not source.get("revision"):
            report.gaps.append("the trace index names no source revision and plan "
                               "sha256: a list without its source proves nothing")
        for label, expected, actual in (
                ("lesson", expected_lessons, sorted(lessons, key=int)),
                ("section 5 extra row", expected_extra,
                 sorted(row["key"] for row in extra_rows)),
                ("5.1 row", expected_51, [row["key"] for row in section51])):
            removed = sorted(set(expected) - set(actual))
            added = sorted(set(actual) - set(expected))
            for item in removed:
                report.gaps.append("the plan no longer holds %s %s (the committed "
                                   "index does): re-read the table" % (label, item))
            for item in added:
                report.gaps.append("the plan holds a new %s %s that the committed "
                                   "index does not: re-read the table"
                                   % (label, item))
        import hashlib
        digest = hashlib.sha256(plan_text.encode("utf-8")).hexdigest()
        if source.get("plan_sha256") and digest != source["plan_sha256"]:
            report.gaps.append("the plan's sha256 is %s, the index was read from %s"
                               % (digest, source["plan_sha256"]))

    # The per-id table.
    contract_ids = parse_contract(_read(contract, "contract"))
    if id_index is not None:
        index = _load_json(id_index, "id_index")
        for key, ids in (("req", contract_ids["req"]), ("ac", contract_ids["ac"])):
            held = list((index.get(key) or {}).keys()) if key == "req" \
                else list(index.get(key) or [])
            if sorted(held) != sorted(ids):
                report.gaps.append("the id index and the contract disagree on %s: "
                                   "%s" % (key, sorted(set(held) ^ set(ids))))
    report.receipts += len(part_receipts)
    report.void_receipts.extend(one["why"] for one in part_receipts
                                if one["state"] == VOID)
    every_id = contract_ids["req"] + contract_ids["ac"]
    for row_id in every_id:
        disposition = disposition_data.get(row_id)
        entry = Row(key=row_id)
        if disposition is None:
            entry.state = GAP
            report.gaps.append("%s has no disposition: an AT, a 3.8 deferral, a "
                               "D-11 drop or the 2026-12-04 supersession" % row_id)
        else:
            entry.state = disposition["kind"]
            if disposition["kind"] == "receipt":
                # S11f: a receipt stands only while the step's files it names
                # are unchanged since its revision. A file on the voiding list
                # that differs between that revision and this head is VOID —
                # never printed as standing, and never counted as one.
                report.receipts += 1
                voiding, why = receipt_standing(
                    disposition, changed_since)
                entry.state = "receipt" if not voiding else "receipt_void"
                if voiding:
                    report.void_receipts.append(why)
            entry.detail = (disposition.get("at") or disposition.get("deferral")
                            or disposition.get("drop")
                            or disposition.get("superseded")
                            or _receipt_detail(disposition)
                            or disposition.get("about") or "")
            if disposition["kind"] == "at":
                at_ids = req_ids(disposition.get("at") or "")
                if not at_ids:
                    entry.state = GAP
                    report.gaps.append("%s is an AT disposition with no AT id"
                                       % row_id)
                else:
                    for at_id in at_ids:
                        row = resolve(at_id)
                        if row.state == GAP:
                            report.gaps.append("%s names the AT %s, which does not "
                                               "resolve" % (row_id, at_id))
                    # the table shows what the AT reaches, not the word "at"
                    entry.state = _state_of(at_ids, resolve)
                    entry.detail = "at " + entry.detail
            elif disposition["kind"] == "deferral":
                if not (disposition.get("deferral")
                        and disposition.get("trigger")):
                    entry.state = GAP
                    report.gaps.append("%s is a deferral with no row or trigger"
                                       % row_id)
            elif disposition["kind"] == "drop":
                if not disposition.get("drop"):
                    entry.state = GAP
                    report.gaps.append("%s is a drop with no ruling" % row_id)
            elif disposition["kind"] == "superseded":
                if not disposition.get("superseded"):
                    entry.state = GAP
                    report.gaps.append("%s is a supersession with no ruling"
                                       % row_id)
            elif disposition["kind"] == "gap":
                entry.state = GAP
                report.gaps.append("%s: the table records that the plan gives it "
                                   "no AT -- %s" % (row_id,
                                                    disposition.get("about")
                                                    or "no reason given"))
        report.issue121.append(entry)
    known = set(every_id)
    for row_id in sorted(disposition_data):
        if row_id not in known:
            raise ReportRefused("disposition_unknown_id", row_id)

    # A gap does not lift a row's state: the state comes from the parts, and the
    # row carries its own gap count beside it.
    gap_ids = [row.key for row in report.issue121 if row.state == GAP]
    for row in report.five_one + report.lessons + report.extra:
        if row.state != GAP:
            row.gaps = len([one for one in row.at_ids
                            if dict((item.key, item) for item in
                                    report.issue121).get(one, Row(key="")).state
                            == GAP])
    for row in report.five_one:
        if row.at_ids == ["per-id table"]:
            row.gaps = len(gap_ids)
            if gap_ids and row.state != GAP:
                row.detail = ("gaps %d: %s" % (len(gap_ids), ", ".join(gap_ids)))

    # The registry must not be wider than the plan: an entry nothing names is a
    # note (a successor id may be named by a disposition only).
    named = set(resolved)
    for row_id, disposition in disposition_data.items():
        named |= set(req_ids(disposition.get("at") or ""))
    for at_id in sorted(registry_data):
        if at_id not in named:
            report.notes.append("the registry holds %s, which no row or "
                                "disposition names" % at_id)

    states = [row.state for row in report.lessons] + \
             [row.state for row in report.five_one] + \
             [row.state for row in report.extra]
    report.covered = sum(1 for state in states if state == COVERED)
    report.partly = sum(1 for state in states if state == PARTLY)
    report.named = sum(1 for state in states if state == NAMED)
    report.pending = sum(1 for state in states if state == PENDING)
    return report


def changed_since(root, revision):
    """The files changed between one revision and this head, from git.

    The revision a receipt names is the commit it ran on;  means it is not
    in this repository (an unreadable answer is not a standing receipt). A
    revision that is not a commit (a run id, a sentence) is refused the same way:
    a receipt is judged by a diff or not shown standing at all.
    """
    import subprocess
    revision = str(revision or "").strip()
    if not revision or " " in revision and not _looks_like_revision(revision):
        return None
    for candidate in (_first_token(revision), revision):
        if not candidate:
            continue
        done = subprocess.run(
            ["git", "-C", str(root), "diff", "--name-only",
             "%s..HEAD" % candidate],
            capture_output=True, text=True, timeout=60)
        if done.returncode == 0:
            return sorted({line.strip() for line in done.stdout.splitlines()
                           if line.strip()})
    return None


def _first_token(text):
    for one in str(text or "").split():
        if len(one) >= 7 and all(ch in "0123456789abcdef" for ch in one.lower()):
            return one
    return ""


def _looks_like_revision(text):
    return bool(_first_token(text))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plan", required=True, help="design/HARNESS_V3_PLAN.md")
    parser.add_argument("--contract", required=True,
                        help="evidence/00-issue121-contract.md")
    parser.add_argument("--registry", default="docs/traceability/at-registry.json")
    parser.add_argument("--dispositions",
                        default="docs/traceability/issue121-dispositions.json")
    parser.add_argument("--id-index", default="docs/traceability/issue121-ids.json")
    parser.add_argument("--trace-index",
                        default="docs/traceability/plan-trace-index.json")
    parser.add_argument("--root", default=".")
    parser.add_argument("--skipped-tests",
                        help="the test ids a run skipped; such a part is named only")
    parser.add_argument("--out", help="write the report markdown here")
    args = parser.parse_args(argv)
    root = Path(args.root)
    for name in ("registry", "dispositions", "id_index", "trace_index"):
        value = getattr(args, name)
        if value and not Path(value).is_absolute():
            setattr(args, name, str(root / value))
    try:
        report = check(plan=args.plan, contract=args.contract,
                       registry=args.registry, dispositions=args.dispositions,
                       root=args.root, id_index=args.id_index,
                       trace_index=args.trace_index,
                       skipped=args.skipped_tests,
                       changed_since=lambda rev: changed_since(root, rev))
    except ReportRefused as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2
    print(report.summary())
    if args.out:
        Path(args.out).write_text(report.brief() + "\n", encoding="utf-8")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
