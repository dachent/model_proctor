#!/usr/bin/env python3
"""interface_freeze — one canonical hash per definition, and one file per note.

Plan 4.9: twelve wave-2 lanes share one schema, the schema and interfaces are
frozen at S2-IF and hashed in CI, and "a post-freeze change needs a lead change
note and re-runs every consumer's contract tests". A single hash over three
files does not allow that: two lanes that change **different** tables or
interfaces would each need a note that invalidates the other's, and the third
note they would need is the one nobody writes at 2 a.m.

So the unit is a **definition**, not a file:

  * `table:<name>` — the table's DDL and the indexes and triggers that belong to
    it (from the migrations' own golden schema);
  * `vocabulary:<kind>` — one closed list and its transition table;
  * `interface:<Name>` — one protocol's method signatures and the refusal codes
    documented for each call, plus the dataclasses it returns;
  * `codec:<name>` — a consumer-visible wire format: the spool request, the
    answer, the snapshot and its two-tick STALE rule;
  * `command:<name>` — the fixed signature of `init`, `reconcile` and `next`;
  * `source:<path>` — the normalised bytes of a source file, for provenance.

The gate is on everything except `source:*`: a comment-only edit changes no
definition and needs no note, which is the point. Hashing is done on normalised
text (UTF-8, no BOM, CRLF and CR to LF), so a checkout setting cannot change a
hash.

**Notes** live in one file each, `docs/baseline/interface-notes/<NNNN>-<slug>.json`,
so two lanes never edit the same file and git never conflicts:

    {"hash": "<combined>", "definitions": {"table:events": "<hash>"},
     "reason": "...", "lead": "...", "at": "2026-12-21T00:00:00"}

The check applies them by name: a definition whose hash differs from the frozen
one must be named by a note whose hash for it is the current one. Two changes to
the same definition therefore need a second note; changes to different
definitions each carry their own and compose. A note with no reason, no lead, no
time, no definitions, or a hash that is neither the frozen nor the current one
is refused by the check itself, not only by `--note`.

`--write` refuses while a freeze file exists: the initial freeze is one act, and
every later change is a note.

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import inspect
import json
import os
import re
import sys
import time
import uuid
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402

# The three source files whose normalised bytes are recorded for provenance.
PARTS = (
    "core/state_schema.py",
    "core/interfaces.py",
    "core/contract_suite.py",
)
FREEZE_RELATIVE = "docs/baseline/interface-freeze.json"
NOTES_RELATIVE = "docs/baseline/interface-notes"
VERSION = 2
BOM = b"\xef\xbb\xbf"
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_SLUG = re.compile(r"[^a-z0-9]+")


class FreezeRefused(RuntimeError):
    """The freeze, a note or the tree cannot be read as the freeze."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail or ''}".strip())


class CheckResult(NamedTuple):
    ok: bool
    reason: str
    detail: str = ""
    changed: tuple = ()
    covered_by: tuple = ()


def canonical_bytes(path):
    """A file's bytes: UTF-8, no BOM, every line ending as LF."""
    raw = Path(path).read_bytes()
    if raw.startswith(BOM):
        raw = raw[len(BOM):]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FreezeRefused("part_not_utf8", f"{path}: {exc}") from None
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def canonical_hash(path):
    return hashlib.sha256(canonical_bytes(path)).hexdigest()


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _table_definitions():
    """One definition per table, with the indexes and triggers that name it."""
    signature = state_schema.expected_signature()
    tables = {name: sql for (kind, name), sql in signature.items()
              if kind == "table"}
    dependents = {name: [] for name in tables}
    loose = []
    for (kind, name), sql in signature.items():
        if kind == "table":
            continue
        match = re.search(r"\bon\s+(\w+)", sql)
        if match and match.group(1) in dependents:
            dependents[match.group(1)].append(sql)
        else:
            loose.append(sql)
    out = {}
    for name, sql in tables.items():
        out["table:" + name] = _hash("\n".join(sorted([sql] + dependents[name])))
    if loose:
        out["table:unattached"] = _hash("\n".join(sorted(loose)))
    return out


def _vocabulary_definitions():
    out = {}
    for kind, words in state_schema.VOCABULARIES.items():
        table = state_schema.TRANSITIONS.get(kind)
        text = repr((tuple(words), sorted((table or {}).items())))
        out["vocabulary:" + kind] = _hash(text)
    return out


def _interface_definitions():
    protos = {
        "StateService": interfaces.StateService,
        "LeaseStore": interfaces.LeaseStore,
        "ReceiptStore": interfaces.ReceiptStore,
        "AuthorityRegister": interfaces.AuthorityRegister,
        "Ledger": interfaces.Ledger,
        "TrackerAdapter": interfaces.TrackerAdapter,
        "CodeHost": interfaces.CodeHost,
    }
    dataclasses = {name: obj for name, obj in vars(interfaces).items()
                   if is_dataclass(obj) and not name.startswith("_")}
    out = {}
    for name, proto in protos.items():
        lines = [name]
        for method, codes in sorted(interfaces.DOCUMENTED_REFUSALS[name].items()):
            signature = str(inspect.signature(getattr(proto, method)))
            lines.append(f"{method}{signature} -> {sorted(codes)}")
        out["interface:" + name] = _hash("\n".join(lines))
    for name, klass in sorted(dataclasses.items()):
        text = repr([(field.name, str(field.type)) for field in fields(klass)])
        out["dataclass:" + name] = _hash(text)
    for command in ("init", "reconcile", "next"):
        out["command:" + command] = _hash(
            f"{command}{inspect.signature(getattr(interfaces, command))}")
    return out


def _codec_definitions():
    """The wire formats a consumer reads: 4.3a item 1, inside the freeze."""
    spool = repr((state_service.REQUEST_SCHEMA, state_service.SNAPSHOT_NAME,
                  state_service.LOCK_NAME, state_service.TEMP_PREFIX,
                  state_service.ID_PATTERN.pattern))
    answer = repr((state_service.ANSWER_SCHEMA,))
    snapshot = repr((state_service.SNAPSHOT_SCHEMA,
                     state_service.DEFAULT_TICK_SECONDS,
                     state_service.STALE_AFTER_TICKS,
                     "STALE at two ticks",
                     "missing, zero-byte, corrupt, wrong shape, no payload or "
                     "future-dated reads STALE with its reason"))
    return {"codec:spool-request": _hash(spool),
            "codec:state-answer": _hash(answer),
            "codec:snapshot": _hash(snapshot)}


def _source_definitions(root):
    out = {}
    for relative in PARTS:
        path = Path(root) / relative
        if not path.is_file():
            raise FreezeRefused("part_missing",
                                f"{relative} is missing; a deleted interface file "
                                "cannot pass the freeze")
        out["source:" + relative] = canonical_hash(path)
    return out


def definitions(root):
    """Every definition this tree has, by name."""
    out = {}
    out.update(_table_definitions())
    out.update(_vocabulary_definitions())
    out.update(_interface_definitions())
    out.update(_codec_definitions())
    out.update(_source_definitions(root))
    return out


def combined(values):
    return _hash("\n".join(f"{name}\0{values[name]}" for name in sorted(values)))


GATED_PREFIXES = ("table:", "vocabulary:", "interface:", "dataclass:",
                  "codec:", "command:")


def _gated(values):
    return {name: value for name, value in values.items()
            if name.startswith(GATED_PREFIXES)}


def notes_dir(freeze_path):
    return Path(freeze_path).parent / Path(NOTES_RELATIVE).name


def _load_freeze(freeze_path):
    path = Path(freeze_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FreezeRefused("freeze_unreadable",
                            f"{path}: {type(exc).__name__}: {exc}") from None
    if (not isinstance(data, dict) or data.get("version") != VERSION
            or not isinstance(data.get("definitions"), dict)
            or not data["definitions"]):
        raise FreezeRefused("freeze_unreadable",
                            f"{path}: not a version {VERSION} freeze file")
    for name, value in data["definitions"].items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise FreezeRefused("freeze_unreadable",
                                f"{path}: a definition is not a name/hash pair")
    return data


def load(freeze_path):
    return _load_freeze(freeze_path)


def write_freeze(root, freeze_path):
    """Write the initial freeze; refuses when one exists (E1)."""
    path = Path(freeze_path)
    if path.exists():
        raise FreezeRefused(
            "freeze_exists",
            f"{path} exists; the initial freeze is one act and every later "
            "change is a note (--note)")
    values = definitions(root)
    record = {
        "version": VERSION,
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "definitions": dict(sorted(values.items())),
        "combined": combined(values),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8", newline="\n")
    return record


def _load_note(path):
    """One note, validated; any wrong shape refuses, whoever wrote it."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FreezeRefused("note_invalid",
                            f"{path}: {type(exc).__name__}: {exc}") from None
    if not isinstance(data, dict):
        raise FreezeRefused("note_invalid", f"{path}: a note is an object")
    if not str(data.get("reason") or "").strip():
        raise FreezeRefused("note_reason_missing", f"{path}: no reason")
    if not str(data.get("lead") or "").strip():
        raise FreezeRefused("note_lead_missing", f"{path}: no lead")
    if not _TIME.match(str(data.get("at") or "")):
        raise FreezeRefused("note_time_missing",
                            f"{path}: no time (YYYY-MM-DDTHH:MM:SS)")
    named = data.get("definitions")
    if not isinstance(named, dict) or not named:
        raise FreezeRefused("note_definitions_missing",
                            f"{path}: a note names the definitions it covers")
    for name, value in named.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise FreezeRefused("note_invalid",
                                f"{path}: a definition is not a name/hash pair")
    return data


def load_notes(freeze_path):
    """Every note, by file name order (the newest is the last)."""
    directory = notes_dir(freeze_path)
    if not directory.is_dir():
        return []
    notes = []
    for path in sorted(directory.glob("*.json")):
        note = _load_note(path)
        note["_path"] = str(path)
        notes.append(note)
    return notes


def add_note(root, freeze_path, reason, lead, names=None, at=None,
             consumer_tests=()):
    """Append one note file naming the definitions it covers."""
    if not str(reason or "").strip():
        raise FreezeRefused("note_reason_missing", "a change note needs a reason")
    if not str(lead or "").strip():
        raise FreezeRefused("note_lead_missing", "a change note names the lead")
    frozen = _load_freeze(freeze_path)
    if frozen is None:
        raise FreezeRefused("freeze_missing",
                            f"{freeze_path}: freeze the interfaces before noting "
                            "a change")
    current = definitions(root)
    base = frozen["definitions"]
    changed = sorted(name for name, value in _gated(current).items()
                     if base.get(name) != value)
    wanted = sorted(names) if names else changed
    if not wanted:
        raise FreezeRefused("note_names_no_change",
                            "no gated definition differs from the freeze")
    unknown = [name for name in wanted if name not in current]
    if unknown:
        raise FreezeRefused("note_unknown_definition", f"{unknown}")
    unchanged = [name for name in wanted if base.get(name) == current[name]]
    if unchanged:
        raise FreezeRefused(
            "note_names_no_change",
            f"{unchanged} is the frozen hash; a note records a change")
    note = {
        "hash": combined({name: current[name] for name in wanted}),
        "definitions": {name: current[name] for name in wanted},
        "reason": str(reason).strip(),
        "lead": str(lead).strip(),
        "at": str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S"),
        "consumer_tests": list(consumer_tests or ()),
    }
    directory = notes_dir(freeze_path)
    directory.mkdir(parents=True, exist_ok=True)
    stem = _SLUG.sub("-", str(reason).lower()).strip("-")[:40] or "change"
    stamp = note["at"].replace("-", "").replace(":", "").replace("T", "")
    path = directory / f"{stamp}-{stem}-{uuid.uuid4().hex[:6]}.json"
    path.write_text(json.dumps(note, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8", newline="\n")
    note["_path"] = str(path)
    return note


def check(root, freeze_path):
    """Compare the tree with the freeze, applying the notes by name."""
    try:
        current = definitions(root)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    try:
        frozen = _load_freeze(freeze_path)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    if frozen is None:
        return CheckResult(False, "freeze_missing",
                           f"{freeze_path} does not exist; freeze the tree")
    try:
        notes = load_notes(freeze_path)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    base = frozen["definitions"]
    gated = _gated(current)
    changed = tuple(sorted(name for name, value in gated.items()
                           if base.get(name) != value))
    if not changed:
        return CheckResult(True, "frozen")
    newest = {}
    for note in notes:
        for name, value in note["definitions"].items():
            if name in gated:
                newest[name] = (value, note)
    covered, uncovered, stale = [], [], []
    for name in changed:
        entry = newest.get(name)
        if entry is None:
            uncovered.append(name)
        elif entry[0] == gated[name]:
            covered.append(name)
        else:
            stale.append(name)
    if uncovered or stale:
        detail = (f"changed: {list(changed)}; "
                  f"without a note: {uncovered}; "
                  f"a note names an older hash: {stale}. A change to the schema "
                  "or an interface needs a lead change note "
                  "(docs/steps/S2.md, 'How a change note works').")
        return CheckResult(False, "changed_without_note", detail, changed,
                           tuple(covered))
    names = tuple(sorted({note["_path"] for note in notes
                          if any(note["definitions"].get(name) == gated[name]
                                 for name in covered)}))
    return CheckResult(True, f"change_note:{len(names)}",
                       f"covering {list(covered)}", changed, names)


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
    parser.add_argument("--definition", action="append", default=[])
    args = parser.parse_args(argv)
    root = Path(args.root)
    freeze_path = Path(args.freeze) if args.freeze else root / FREEZE_RELATIVE

    try:
        if args.write:
            record = write_freeze(root, freeze_path)
            print(json.dumps({"written": str(freeze_path),
                              "combined": record["combined"],
                              "definitions": len(record["definitions"])},
                             indent=2))
            return 0
        if args.note:
            note = add_note(root, freeze_path, args.reason, args.lead,
                            names=args.definition or None)
            print(json.dumps(note, indent=2))
            return 0
    except FreezeRefused as exc:
        print(str(exc))
        return 2
    if args.show:
        values = definitions(root)
        print(json.dumps({"version": VERSION, "combined": combined(values),
                          "definitions": len(values)}, indent=2))
        return 0
    if args.check:
        result = check(root, freeze_path)
        print(json.dumps(result._asdict(), indent=2))
        return 0 if result.ok else 1
    parser.error("nothing to do: pass --check, --show, --write or --note")
    return 2


if __name__ == "__main__":
    sys.exit(main())
