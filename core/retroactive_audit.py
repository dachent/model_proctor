#!/usr/bin/env python3
"""The retroactive audit of bootstrap records (plan 4.5, S11-inc).

The build's bootstrap records are claims: a step merged at a SHA, a run ended
green, a lane's session id, a count in a report. This script re-reads each
claim's source and decides. Four outcomes, and only one of them is clean:

* CONFIRMED -- the source was read and says what the record says;
* MISMATCH -- the source was read and says something else;
* MISSING_SOURCE -- the file the record names does not exist;
* UNREADABLE -- the file exists and cannot be read or parsed, or it is a
  reparse point (a junction is not a symlink to `os.path.islink`, and the audit
  never follows one).

A record set that is empty, a records file that is missing or unreadable, and a
claim with no source are all refusals: a pass over nothing is not a pass. The
report counts what was found, read and checked, so a run that silently skipped a
source cannot read as clean (CTL-2).

Python 3.10, standard library only.
"""
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import sweeper

CONFIRMED, MISMATCH, MISSING, UNREADABLE, REFUSED = (
    "confirmed", "mismatch", "missing_source", "unreadable", "refused")


class AuditRefused(RuntimeError):
    """An input the audit refuses; `code` names why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class Outcome:
    record_id: str
    kind: str
    outcome: str
    detail: str = ""
    claim: Any = None
    observed: Any = None


@dataclass
class Report:
    records: str
    outcomes: List[Outcome] = field(default_factory=list)

    @property
    def counts(self) -> Dict[str, int]:
        out = {CONFIRMED: 0, MISMATCH: 0, MISSING: 0, UNREADABLE: 0, REFUSED: 0}
        for item in self.outcomes:
            out[item.outcome] += 1
        return out

    @property
    def found(self) -> int:
        return len(self.outcomes)

    @property
    def clean(self) -> bool:
        return bool(self.outcomes) and all(item.outcome == CONFIRMED
                                           for item in self.outcomes)

    def summary(self) -> str:
        counts = self.counts
        head = ("%s: found %d, confirmed %d, mismatch %d, missing %d, unreadable "
                "%d, refused %d" % ("CLEAN" if self.clean else "NOT CLEAN",
                                    self.found, counts[CONFIRMED], counts[MISMATCH],
                                    counts[MISSING], counts[UNREADABLE],
                                    counts[REFUSED]))
        lines = [head]
        for item in self.outcomes:
            if item.outcome != CONFIRMED:
                lines.append("  %s (%s): %s -- %s" % (item.record_id, item.kind,
                                                      item.outcome, item.detail))
        return "\n".join(lines)

    def as_dict(self) -> Dict[str, Any]:
        return {"records": self.records, "clean": self.clean,
                "counts": self.counts, "outcomes": [
                    {"id": item.record_id, "kind": item.kind,
                     "outcome": item.outcome, "detail": item.detail,
                     "claim": item.claim, "observed": item.observed}
                    for item in self.outcomes]}


def _is_reparse_point(path: Path) -> bool:
    """The shipped test (`core/sweeper.py`): a junction is not a symlink."""
    return sweeper.is_reparse_point(path)


def _reparse_component(path: Path) -> Path:
    """The first reparse point on the way to `path` (itself included), or None.

    A source reached through a junction can point anywhere, and measuring
    through one measures another tree, so the audit stops at the first one.
    """
    current = Path(path)
    chain = [current] + list(current.parents)
    for item in chain:
        if _is_reparse_point(item):
            return item
    return None


def _read_text(path: Path) -> str:
    if not path.exists():
        raise AuditRefused(MISSING, str(path))
    component = _reparse_component(path)
    if component is not None:
        raise AuditRefused(REFUSED,
                           f"{component} is a reparse point and is not followed")
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise AuditRefused(UNREADABLE, f"{path}: {type(exc).__name__}") from None


def _walk(value: Any, dotted: str) -> Any:
    current = value
    for part in dotted.split("."):
        if not part:
            continue
        if isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                raise KeyError(part) from None
        elif isinstance(current, dict):
            if part not in current:
                raise KeyError(part)
            current = current[part]
        else:
            raise KeyError(part)
    return current


def _check(record: Dict[str, Any], base: Path,
           records_path: Optional[Path] = None) -> Outcome:
    record_id = str(record.get("id") or "")
    kind = str(record.get("kind") or "")
    source = record.get("source")
    if not isinstance(source, dict) or not source.get("file"):
        raise AuditRefused("record_invalid", f"{record_id}: no source file")
    path = Path(source["file"])
    if not path.is_absolute():
        path = base / path
    if records_path is not None and os.path.normcase(os.path.abspath(str(path)))             == os.path.normcase(os.path.abspath(str(records_path))):
        return Outcome(record_id, kind, "refused",
                       f"{path} is the record set itself: a claim can not cite "
                       f"its own file", claim=record.get("claim"))
    if "claim" not in record:
        raise AuditRefused("record_invalid", f"{record_id}: no claim")
    claim = record["claim"]
    if claim is None:
        raise AuditRefused("record_invalid", f"{record_id}: the claim is null")
    try:
        if source.get("json_path"):
            text = _read_text(path)
            try:
                data = json.loads(text)
            except ValueError:
                raise AuditRefused(UNREADABLE, f"{path}: not JSON") from None
            try:
                observed = _walk(data, source["json_path"])
            except KeyError:
                return Outcome(record_id, kind, MISMATCH,
                               f"{path}: `{source['json_path']}` is not there",
                               claim=claim)
        elif source.get("regex"):
            text = _read_text(path)
            found = re.findall(source["regex"], text, re.M)
            observed = len(found)
            if not observed:
                return Outcome(record_id, kind, MISMATCH,
                               f"{path}: the pattern {source['regex']!r} matches "
                               f"nothing, so it confirms nothing", claim=claim,
                               observed=observed)
        elif source.get("sha256"):
            _read_text(path)                      # the refusals still apply
            import hashlib
            try:
                observed = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError as exc:
                raise AuditRefused(UNREADABLE,
                                   f"{path}: {type(exc).__name__}") from None
        else:
            raise AuditRefused("record_invalid",
                               f"{record_id}: no json_path, regex or sha256")
    except AuditRefused as exc:
        return Outcome(record_id, kind, exc.code, exc.detail, claim=claim)
    if type(observed) is not type(claim) or observed != claim:
        return Outcome(record_id, kind, MISMATCH,
                       f"record says {claim!r}, the source says {observed!r}",
                       claim=claim, observed=observed)
    return Outcome(record_id, kind, CONFIRMED, str(path), claim=claim,
                   observed=observed)


def audit(source, base: Optional[str] = None) -> Report:
    """Re-read every claim of the record set at `source`."""
    path = Path(source)
    if not path.is_file():
        raise AuditRefused("records_missing", str(path))
    text = _read_text(path)
    try:
        data = json.loads(text)
    except ValueError:
        raise AuditRefused("records_unreadable", f"{path}: not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise AuditRefused("records_unreadable",
                           "the record set is not {\"records\": [...]}")
    if not data["records"]:
        raise AuditRefused("records_empty",
                           "an empty record set is not an audit")
    base_path = Path(base) if base else path.parent
    seen_ids = set()
    for record in data["records"]:
        if not isinstance(record, dict):
            raise AuditRefused("records_unreadable", "a record is not an object")
        if record.get("id"):
            if str(record["id"]) in seen_ids:
                raise AuditRefused("record_invalid",
                                   f"the id {record['id']!r} is used twice")
            seen_ids.add(str(record["id"]))
        source = record.get("source")
        if isinstance(source, dict) and source.get("regex"):
            try:
                re.compile(source["regex"])
            except re.error as exc:
                raise AuditRefused("record_invalid",
                                   f"{record.get('id')}: the pattern is not "
                                   f"valid: {exc}") from None
    report = Report(records=str(path))
    for record in data["records"]:
        if not isinstance(record, dict):
            raise AuditRefused("records_unreadable", "a record is not an object")
        report.outcomes.append(_check(record, base_path, path))
    return report


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--records", required=True)
    parser.add_argument("--base", help="the directory relative sources resolve against")
    parser.add_argument("--out", help="write the report JSON here")
    args = parser.parse_args(argv)
    try:
        report = audit(args.records, base=args.base)
    except AuditRefused as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2
    print(report.summary())
    if args.out:
        Path(args.out).write_text(json.dumps(report.as_dict(), indent=2) + "\n",
                                  encoding="utf-8")
    return 0 if report.clean else 1


if __name__ == "__main__":
    sys.exit(main())
