#!/usr/bin/env python3
"""Write the traceability register from the recount's record (S4-O52, S4-train8).

A record names, for every part it covers, whether the part is **entered** from an
outside reader's row or **open** with the half it is missing. The record names
its own pass in `mark` (the recount of S4-O52 wrote `r52:`, the recut of
S4-train8 `recut:`); the mark keeps the two readings apart in a part's note. This
tool is the only writer:

* an `enter` row is written only when the review file can be read and the row
  stands in it, one whole row, by the report's own rule (`_quote_state`); its
  `test_hash` is the hash of the named tests at this head. A row the tool cannot
  read is **held**: no `checked_by` is written, and the answer names the part
  and the reason.
* an `open` row writes the reason into the part's `note` and **takes an earlier
  entry out** -- a part comes back only through an `enter` row, so the 83 parts
  O52 entered on "the code looks the same" and the recut refused are open here
  with the reader's own reason.
* the registry is written **once**, at the end, through a temporary file and
  `os.replace`: a run cut short leaves no half-written register and withdraws
  nothing. A second run over a register it already wrote changes no byte --
  running it twice is the same as running it once.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

CORE = Path(__file__).resolve().parents[1] / "core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

import traceability_report as tr  # noqa: E402

#: The pass a record names, when it names none: the recount of S4-O52.
MARK = "r52:"
#: Every mark a record of this tool may have written into a note.
MARKS = ("r52:", "recut:")

#: The controls this module carries (CTL-1): the registry's own ids.
CONTROLS = (
    "ctl-o52-row-held",
)


def _load(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _segment(row: Dict[str, Any], mark: str) -> str:
    """The one sentence this tool adds to a part's note."""
    if row.get("after") == "enter":
        name = Path(row["review"]).name
        line = str(row.get("row") or "").rsplit(":", 1)[-1]
        return ("%s entered from %s:%s, the newest row that is this part's own; "
                "its cut names this part at %s; not re-run here"
                % (mark, name, line, row.get("base") or "the review's head"))
    return "%s open -- %s" % (mark, row.get("why") or "no review row holds")


def _with_segment(note: str, segment: str) -> str:
    """The note with this run's one segment last, replacing an older one of ours."""
    text = str(note or "")
    cuts = [text.find(mark) for mark in MARKS if text.find(mark) >= 0]
    if cuts:
        text = text[:min(cuts)].rstrip("; ").rstrip()
    return "%s; %s" % (text, segment) if text else segment


def apply(record: Dict[str, Any], registry_path, root, reviews=None) -> Dict[str, Any]:
    """Write the register from the record; one atomic write, never twice."""
    registry_path = Path(registry_path)
    root = Path(root)
    reviews = Path(reviews) if reviews is not None else registry_path.parent / "reviews"
    data = _load(registry_path)
    entries = data.get("entries") or {}
    answer: Dict[str, Any] = {"written": 0, "unchanged": 0, "held": [],
                              "why": {}, "open": 0}
    mark = str(record.get("mark") or MARK)
    for part_id, row in sorted((record.get("parts") or {}).items()):
        at_id, _, index = part_id.partition("#")
        entry = entries.get(at_id) or {}
        parts = entry.get("parts") or []
        if not index.isdigit() or int(index) > len(parts):
            answer["held"].append(part_id)
            answer["why"][part_id] = "the registry holds no such part"
            continue
        part = parts[int(index) - 1]
        segment = _segment(row, mark)
        if row.get("after") != "enter":
            note = _with_segment(part.get("note"), segment)
            if note == part.get("note") and not part.get("checked_by"):
                answer["unchanged"] += 1
            else:
                part["note"] = note
                part.pop("checked_by", None)
                answer["open"] += 1
            continue
        review = reviews / Path(str(row.get("review") or "")).name
        if not review.is_file():
            answer["held"].append(part_id)
            answer["why"][part_id] = ("the review %s cannot be read"
                                      % review.name)
            continue
        try:
            held = review.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            answer["held"].append(part_id)
            answer["why"][part_id] = ("the review %s cannot be read (%s)"
                                      % (review.name, type(exc).__name__))
            continue
        words = str(row.get("words") or "")
        if not words:
            words = _words_at(held, str(row.get("row") or ""))
            row = dict(row, words=words)
        state, why = tr._quote_state(held, words, part_id, str(row.get("row") or ""),
                                    str(row.get("review") or ""))
        if state != tr.CHECKED:
            answer["held"].append(part_id)
            answer["why"][part_id] = why
            continue
        refs = part.get("test")
        refs = [refs] if isinstance(refs, str) else list(refs or [])
        try:
            hashes = [tr.test_source_hash(str(ref), root) for ref in refs]
        except tr.ReportRefused as exc:
            answer["held"].append(part_id)
            answer["why"][part_id] = "%s: %s" % (exc.code, exc.detail)
            continue
        wanted = {"review": str(row["review"]), "row": str(row.get("row") or ""),
                  "words": words, "test_hash": hashes}
        note = _with_segment(part.get("note"), segment)
        if part.get("checked_by") == wanted and part.get("note") == note:
            answer["unchanged"] += 1
            continue
        part["checked_by"] = wanted
        part["note"] = note
        answer["written"] += 1
    text = json.dumps(data, indent=2, ensure_ascii=False)
    temporary = registry_path.with_suffix(registry_path.suffix + ".r52tmp")
    with open(temporary, "w", encoding="utf-8", newline="\r\n") as handle:
        handle.write(text + "\n")
    os.replace(temporary, registry_path)
    return answer


def _words_at(held: str, pointer: str) -> str:
    """The whole line the record's pointer names, when it names one."""
    number = pointer.rsplit(":", 1)[-1]
    if not number.isdigit():
        return ""
    lines = held.splitlines()
    if 1 <= int(number) <= len(lines):
        return lines[int(number) - 1].strip()
    return ""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", default="docs/traceability/recount-r52.json")
    parser.add_argument("--registry", default="docs/traceability/at-registry.json")
    parser.add_argument("--root", default=".")
    parser.add_argument("--reviews")
    args = parser.parse_args(argv)
    root = Path(args.root)
    for name in ("record", "registry", "reviews"):
        value = getattr(args, name)
        if value and not Path(value).is_absolute():
            setattr(args, name, str(root / value))
    record = _load(Path(args.record))
    answer = apply(record, args.registry, root, args.reviews)
    answer["code"] = "held" if answer["held"] else "ok"
    print(json.dumps({key: (value if key != "why" else value)
                      for key, value in answer.items()}, indent=1))
    for part_id in answer["held"]:
        print("  held: %s -- %s" % (part_id, answer["why"][part_id]))
    return 0 if not answer["held"] else 1


if __name__ == "__main__":
    sys.exit(main())
