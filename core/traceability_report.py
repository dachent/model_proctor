#!/usr/bin/env python3
"""The traceability report (plan 4.3 S11-inc R7/R11, plan 5 and 5.1).

Three tables, one report:

1. **Every in-scope lesson** of plan 1.1 and 1.2, with the AT ids section 5 gives
   it and the step that owns them. A lesson without a row in section 5, and a
   section-5 row that names no lesson, are both reported -- never skipped.
2. **Every row of 5.1**, with its AT ids and step.
3. **The per-id #121 table** (R001-R116, AC01-AC28 from the contract), each id
   with one disposition: an AT and its step, a 3.8 deferral, a D-11 drop, or the
   2026-12-04 supersession. An id with none fails the report; a disposition for
   an id the contract does not have, and two dispositions for one id, are
   refused.

Each AT id is resolved through `docs/traceability/at-registry.json`: `built`
must name a test this repository holds (a missing test is reported), `pending`
must name the step that writes it, and `alias` must point at an id the registry
holds. The registry is the repo's own data; the plan and the contract are read
from the paths given on the command line, so their text never enters this tree.

The committed id index `docs/traceability/issue121-ids.json` is compared with the
contract's own ids when `--contract` is given, so a new id cannot slip past the
table unnoticed.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

REQ_ID = re.compile(r"\b([A-Z]{2,4}-\d[A-Za-z]?)\b")
PLAN_ID = re.compile(r"\b(P0-[abc])\b")
LESSON_ITEM = re.compile(r"^\d+\. \*\*#(\d+)\b")
LESSON_ROW = re.compile(r"^\| (\d+) \|")
OUT_OF_SCOPE = re.compile(r"^\| #(\d+)\b")
R_ID = re.compile(r"^R\d{3}$")
AC_ID = re.compile(r"^AC\d{2}$")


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
    status: str = ""
    detail: str = ""


@dataclass
class Report:
    lessons: List[Row] = field(default_factory=list)
    five_one: List[Row] = field(default_factory=list)
    issue121: List[Row] = field(default_factory=list)
    gaps: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.gaps

    def summary(self) -> str:
        head = ("%s: %d lesson(s), %d row(s) of 5.1, %d #121 id(s), %d gap(s)"
                % ("COMPLETE" if self.ok else "GAPS", len(self.lessons),
                   len(self.five_one), len(self.issue121), len(self.gaps)))
        lines = [head] + ["  %s" % gap for gap in self.gaps]
        return "\n".join(lines)

    def brief(self) -> str:
        lines = ["# Traceability report", "", "## Lessons (plan 1.1 and 1.2), with their AT",
                 "", "| lesson | AT id(s) | step | state |", "|---|---|---|---|"]
        for row in self.lessons:
            lines.append("| #%s | %s | %s | %s |"
                         % (row.key, ", ".join(row.at_ids) or "**none**",
                            row.step or "-", row.status or "-"))
        lines += ["", "## Plan 5.1 rows", "", "| row | AT id(s) | step | state |",
                  "|---|---|---|---|"]
        for row in self.five_one:
            lines.append("| %s | %s | %s | %s |"
                         % (row.key, ", ".join(row.at_ids) or "**none**",
                            row.step or "-", row.status or "-"))
        lines += ["", "## Per-id #121 table (R001-R116, AC01-AC28)", "",
                  "| id | disposition | where |", "|---|---|---|"]
        for row in self.issue121:
            lines.append("| %s | %s | %s |" % (row.key, row.status, row.detail))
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
    """`|---|---|` is a table rule, not a row."""
    return bool(cells) and all(set(cell) <= set("-: ") for cell in cells)


def req_ids(text: str) -> List[str]:
    found = []
    for match in REQ_ID.findall(text or ""):
        if match not in found:
            found.append(match)
    for match in PLAN_ID.findall(text or ""):
        if match not in found:
            found.append(match)
    return found


def parse_lessons(text: str) -> Dict[str, str]:
    """Every in-scope lesson id, with the section it was listed in."""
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
        raise ReportRefused("plan_unreadable",
                            "no lesson of 1.1 or 1.2 was found")
    for line in _section(text, r"^### 1\.4", r"^## 2\."):
        match = OUT_OF_SCOPE.match(line)
        if match:
            out.pop(match.group(1), None)
    return out


def parse_section5(text: str) -> List[Dict[str, Any]]:
    rows = []
    for line in _section(text, r"^## 5\. ", r"^### 5\.1"):
        if not line.startswith("|") or line.startswith("| # |"):
            continue
        cells = _cells(line)
        if len(cells) < 4 or _is_separator(cells):
            continue
        rows.append({"key": cells[0], "ids": req_ids(cells[1]),
                     "step": cells[2], "at": cells[3]})
    if not rows:
        raise ReportRefused("plan_unreadable", "section 5 holds no row")
    return rows


def parse_section51(text: str) -> List[Dict[str, Any]]:
    rows = []
    for line in _section(text, r"^### 5\.1", r"^### 5\.2"):
        if not line.startswith("|") or line.startswith("| Source |"):
            continue
        cells = _cells(line)
        if len(cells) < 4 or _is_separator(cells):
            continue
        ids = req_ids(cells[1]) or [cells[1]]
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
        raise ReportRefused("contract_unreadable",
                            "no R0nn or ACnn row was found")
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
        if kind not in ("at", "deferral", "drop", "superseded"):
            raise ReportRefused("dispositions_invalid",
                                f"{row['ids']}: kind {kind!r}")
        for key in row["ids"].split(","):
            for one in _expand(key):
                if one in out:
                    raise ReportRefused("disposition_duplicate", one)
                out[one] = row
    return out


def load_registry(path) -> Dict[str, Dict[str, Any]]:
    data = _load_json(path, "registry")
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ReportRefused("registry_invalid", "the file is not {\"entries\": {}}")
    return data["entries"]


def _resolve_test(ref: str, root: Path) -> Optional[str]:
    """None when the ref resolves, else why it does not."""
    path_text, _, name = ref.partition("::")
    path = root / path_text
    if not path.is_file():
        return "%s: no such file" % path_text
    if not name:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "%s: unreadable" % path_text
    parts = [part for part in name.split(".") if part]
    for part in parts:
        if not re.search(r"\b%s\b" % re.escape(part), text):
            return "%s: %s is not in %s" % (ref, part, path_text)
    return None


def _registry_row(at_id: str, registry: Dict[str, Dict[str, Any]],
                  root: Path, gaps: List[str]) -> Row:
    entry = registry.get(at_id)
    row = Row(key=at_id, at_ids=[at_id])
    if entry is None:
        row.status = "NO REGISTRY ENTRY"
        gaps.append("%s has no entry in the AT registry" % at_id)
        return row
    row.step = str(entry.get("step") or "")
    status = entry.get("status")
    row.status = str(status)
    if status == "pending":
        if not row.step:
            gaps.append("%s is pending but names no step" % at_id)
        return row
    if status == "alias":
        target = entry.get("of")
        if not target or target not in registry:
            gaps.append("%s is an alias of %r, which the registry does not hold"
                        % (at_id, target))
        return row
    if status != "built":
        gaps.append("%s has status %r" % (at_id, status))
        return row
    tests = entry.get("tests") or []
    if not tests:
        gaps.append("%s is built but names no test" % at_id)
    for ref in tests:
        problem = _resolve_test(ref, root)
        if problem:
            gaps.append("%s: %s" % (at_id, problem))
    return row


def check(*, plan, contract, registry, dispositions, root, id_index=None) -> Report:
    """Build the report; every gap it names fails it."""
    plan_text = _read(plan, "plan")
    registry_data = load_registry(registry)
    disposition_data = load_dispositions(dispositions)
    root_path = Path(root)

    lessons = parse_lessons(plan_text)
    section5 = parse_section5(plan_text)
    section51 = parse_section51(plan_text)
    report = Report()

    by_lesson: Dict[str, Dict[str, Any]] = {}
    for row in section5:
        key = row["key"]
        if re.fullmatch(r"\d+", key):
            if key not in lessons:
                report.gaps.append("plan section 5 row #%s names no lesson of 1.1, "
                                   "1.2 or 1.4" % key)
            by_lesson.setdefault(key, row)
        else:
            report.notes.append("extra section 5 row %s" % key)
            by_lesson.setdefault("row:" + key, row)

    for lesson in sorted(lessons, key=int):
        row = by_lesson.get(lesson)
        entry = Row(key=lesson)
        if row is None:
            entry.status = "NO AT"
            report.gaps.append("lesson #%s has no row in section 5: a missing AT "
                               "is not skipped" % lesson)
            report.lessons.append(entry)
            continue
        entry.at_ids, entry.step = row["ids"], row["step"]
        if not entry.at_ids:
            entry.status = "NO AT ID"
            report.gaps.append("lesson #%s names no AT id" % lesson)
        else:
            entry.status = "listed"
        report.lessons.append(entry)

    resolved: Dict[str, Row] = {}
    for lesson_row in report.lessons:
        for at_id in lesson_row.at_ids:
            if at_id not in resolved:
                resolved[at_id] = _registry_row(at_id, registry_data, root_path,
                                                report.gaps)

    for row in section51:
        entry = Row(key=row["key"], at_ids=row["ids"], step=row["step"],
                    status="listed")
        if not entry.at_ids:
            entry.status = "NO AT ID"
            report.gaps.append("5.1 row %s names no AT id" % row["key"])
        report.five_one.append(entry)
        for at_id in entry.at_ids:
            if at_id not in resolved:
                resolved[at_id] = _registry_row(at_id, registry_data, root_path,
                                                report.gaps)

    for at_id in sorted(registry_data):
        if at_id in resolved:
            continue
        entry = registry_data[at_id]
        if entry.get("status") == "alias" and entry.get("of") in resolved:
            resolved[at_id] = Row(key=at_id, at_ids=[at_id], status="alias")
            continue
        report.notes.append("the registry holds %s, which plan 5 and 5.1 do not "
                            "name" % at_id)

    # The per-id table.
    contract_ids = parse_contract(_read(contract, "contract"))
    index = None
    if id_index is not None:
        index = _load_json(id_index, "id_index")
        for key, ids in (("req", contract_ids["req"]), ("ac", contract_ids["ac"])):
            held = list((index.get(key) or {}).keys()) if key == "req" \
                else list(index.get(key) or [])
            if sorted(held) != sorted(ids):
                report.gaps.append("the id index and the contract disagree on %s: "
                                   "%s" % (key, sorted(set(held) ^ set(ids))))
    every_id = contract_ids["req"] + contract_ids["ac"]
    for row_id in every_id:
        disposition = disposition_data.get(row_id)
        entry = Row(key=row_id)
        if disposition is None:
            entry.status = "NO DISPOSITION"
            report.gaps.append("%s has no disposition: an AT, a 3.8 deferral, a "
                               "D-11 drop or the 2026-12-04 supersession" % row_id)
        else:
            entry.status = disposition["kind"]
            entry.detail = (disposition.get("at") or disposition.get("deferral")
                            or disposition.get("drop")
                            or disposition.get("superseded") or "")
            if disposition["kind"] == "at" and not disposition.get("at"):
                report.gaps.append("%s is an AT disposition with no AT id" % row_id)
            if disposition["kind"] == "deferral" and not disposition.get("deferral"):
                report.gaps.append("%s is a deferral with no row or trigger" % row_id)
            if disposition["kind"] == "drop" and not disposition.get("drop"):
                report.gaps.append("%s is a drop with no ruling" % row_id)
        report.issue121.append(entry)
    known = set(every_id)
    for row_id in sorted(disposition_data):
        if row_id not in known:
            raise ReportRefused("disposition_unknown_id", row_id)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plan", required=True, help="design/HARNESS_V3_PLAN.md")
    parser.add_argument("--contract", required=True,
                        help="evidence/00-issue121-contract.md")
    parser.add_argument("--registry",
                        default="docs/traceability/at-registry.json")
    parser.add_argument("--dispositions",
                        default="docs/traceability/issue121-dispositions.json")
    parser.add_argument("--id-index", default="docs/traceability/issue121-ids.json")
    parser.add_argument("--root", default=".")
    parser.add_argument("--out", help="write the report markdown here")
    args = parser.parse_args(argv)
    try:
        report = check(plan=args.plan, contract=args.contract,
                       registry=args.registry, dispositions=args.dispositions,
                       root=args.root, id_index=args.id_index)
    except ReportRefused as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2
    print(report.summary())
    if args.out:
        Path(args.out).write_text(report.brief() + "\n", encoding="utf-8")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
