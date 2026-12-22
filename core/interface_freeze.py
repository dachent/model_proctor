#!/usr/bin/env python3
"""interface_freeze — one canonical hash over the schema and the interfaces.

Plan 4.9: twelve wave-2 lanes share one schema, the schema and interfaces are
frozen at S2-IF and hashed in CI, and "a post-freeze change needs a lead change
note and re-runs every consumer's contract tests". This module is that hash and
that note.

  * The parts are `core/state_schema.py` (the DDL and the vocabulary),
    `core/interfaces.py` (the signatures and the documented refusals) and
    `core/contract_suite.py` (what a consumer runs). One hash is taken over
    each, and one combined hash over the set.
  * The hash is canonical: UTF-8, a leading BOM removed, CRLF and CR normalised
    to LF. A CRLF checkout and an LF checkout agree (5.1 RUN-2/LED-3 row), and a
    checkout setting cannot make CI disagree with the file in the repo.
  * The freeze file is reviewed in the repository. `check` fails when the tree
    and the file disagree, unless the newest note names the hash the tree has —
    that note is the lead's, and the PR that carries it is the record.
  * A missing part is a failure (`part_missing`), never an empty hash: a deleted
    interface file would otherwise pass every consumer.

The initial freeze is written by the step that builds the interfaces; every
later change needs a note (`docs/steps/S2.md` says how one works).

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import NamedTuple, Optional

PARTS = (
    "core/state_schema.py",
    "core/interfaces.py",
    "core/contract_suite.py",
)
FREEZE_RELATIVE = "docs/baseline/interface-freeze.json"
VERSION = 1
BOM = b"\xef\xbb\xbf"


class FreezeRefused(RuntimeError):
    """The freeze file or the tree cannot be read as the freeze."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}".strip())


class CheckResult(NamedTuple):
    ok: bool
    reason: str
    detail: str = ""
    expected: Optional[str] = None
    actual: Optional[str] = None
    note: Optional[dict] = None


def canonical_bytes(path):
    """The part's bytes: UTF-8, no BOM, every line ending as LF.

    A file that is not UTF-8 is refused rather than hashed: two different
    decodings of one byte string would otherwise agree.
    """
    raw = Path(path).read_bytes()
    if raw.startswith(BOM):
        raw = raw[len(BOM):]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FreezeRefused("part_not_utf8", f"{path}: {exc}") from None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.encode("utf-8")


def canonical_hash(path):
    return hashlib.sha256(canonical_bytes(path)).hexdigest()


def fingerprint(root):
    """Per-part hashes plus the combined hash over the sorted set."""
    root = Path(root)
    parts = {}
    for relative in PARTS:
        path = root / relative
        if not path.is_file():
            raise FreezeRefused("part_missing",
                                f"{relative} is missing; a deleted interface file "
                                "cannot pass the freeze")
        parts[relative] = canonical_hash(path)
    combined = hashlib.sha256(
        "\n".join(f"{name}\0{parts[name]}" for name in sorted(parts)).encode("utf-8")
    ).hexdigest()
    return {"version": VERSION, "parts": parts, "combined": combined}


def _load(freeze_path):
    path = Path(freeze_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FreezeRefused("freeze_unreadable",
                            f"{path}: {type(exc).__name__}: {exc}") from None
    if (not isinstance(data, dict) or data.get("version") != VERSION
            or not isinstance(data.get("parts"), dict)
            or not isinstance(data.get("combined"), str)
            or not isinstance(data.get("notes"), list)):
        raise FreezeRefused("freeze_unreadable",
                            f"{path}: not a version {VERSION} freeze file")
    return data


def load(freeze_path):
    return _load(freeze_path)


def write_freeze(root, freeze_path):
    """Write the freeze from the tree; keeps every note already recorded."""
    data = fingerprint(root)
    # A corrupt freeze file refuses rather than being replaced: rewriting it
    # would drop the change notes it holds, and a note is the only record that
    # a post-freeze change was approved.
    existing = _load(freeze_path)
    record = {
        "version": VERSION,
        "parts": data["parts"],
        "combined": data["combined"],
        "notes": (existing or {}).get("notes", []),
    }
    path = Path(freeze_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8", newline="\n")
    return record


def add_note(root, freeze_path, reason, lead, at=None):
    """Append a change note naming the hash the tree has now.

    The note is the lead's: it names the new hash, the reason, and the lead. A
    note without a reason or a lead is refused, because it would approve every
    later change to the same hash and record nothing.
    """
    if not str(reason or "").strip():
        raise FreezeRefused("note_reason_missing", "a change note needs a reason")
    if not str(lead or "").strip():
        raise FreezeRefused("note_lead_missing", "a change note names the lead")
    data = fingerprint(root)
    path = Path(freeze_path)
    record = _load(path)
    if record is None:
        raise FreezeRefused("freeze_missing",
                            f"{path}: freeze the interfaces before noting a change")
    note = {
        "hash": data["combined"],
        "parts": data["parts"],
        "reason": str(reason).strip(),
        "lead": str(lead).strip(),
        "at": str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    record["notes"].append(note)
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8", newline="\n")
    return note


def check(root, freeze_path):
    """Compare the tree with the freeze; a matching newest note stands for a change."""
    try:
        data = fingerprint(root)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    try:
        record = _load(freeze_path)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    if record is None:
        return CheckResult(False, "freeze_missing",
                           f"{freeze_path} does not exist; freeze the tree",
                           actual=data["combined"])
    if record["combined"] == data["combined"]:
        return CheckResult(True, "frozen", "", record["combined"], data["combined"])
    changed = sorted(name for name in PARTS
                     if record["parts"].get(name) != data["parts"][name])
    notes = record.get("notes") or []
    last = notes[-1] if notes else None
    if last is not None and last.get("hash") == data["combined"]:
        return CheckResult(True, f"change_note:{len(notes)}",
                           f"covering {', '.join(changed) or 'the set'}",
                           record["combined"], data["combined"], note=last)
    return CheckResult(
        False, "changed_without_note",
        f"changed part(s): {', '.join(changed) or 'unknown'}; the tree hash is "
        f"{data['combined']}, the freeze says {record['combined']}. Add a change "
        "note (docs/steps/S2.md) and re-run every consumer's contract tests.",
        record["combined"], data["combined"])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="the interface freeze")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--freeze", default=None)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--note", action="store_true")
    parser.add_argument("--reason", default="")
    parser.add_argument("--lead", default="")
    args = parser.parse_args(argv)
    root = Path(args.root)
    freeze_path = Path(args.freeze) if args.freeze else root / FREEZE_RELATIVE

    if args.write:
        record = write_freeze(root, freeze_path)
        print(json.dumps({"written": str(freeze_path),
                          "combined": record["combined"]}, indent=2))
        return 0
    if args.note:
        try:
            note = add_note(root, freeze_path, args.reason, args.lead)
        except FreezeRefused as exc:
            print(str(exc))
            return 2
        print(json.dumps(note, indent=2))
        return 0
    if args.show:
        print(json.dumps(fingerprint(root), indent=2))
        return 0
    if args.check:
        result = check(root, freeze_path)
        print(json.dumps(result._asdict(), indent=2))
        return 0 if result.ok else 1
    parser.error("nothing to do: pass --check, --show, --write or --note")
    return 2


if __name__ == "__main__":
    sys.exit(main())
