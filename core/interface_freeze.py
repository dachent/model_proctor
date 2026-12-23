#!/usr/bin/env python3
"""interface_freeze — one canonical hash per definition, and one file per note.

Plan 4.9: twelve wave-2 lanes share one schema, the schema and interfaces are
frozen at S2-IF and hashed in CI, and "a post-freeze change needs a lead change
note and re-runs every consumer's contract tests". A single hash over three
files does not allow that: two lanes that change **different** tables or
interfaces would each need a note that invalidates the other's.

So the unit is a **definition**, not a file:

  * `table:<name>` — the table's DDL and the indexes and triggers that name it;
  * `vocabulary:<kind>` — one closed list and its transition table;
  * `interface:<Name>` — one protocol's method signatures;
  * `refusals:<Name>` — the codes documented for each call, implicit ones
    included, because a consumer reads both;
  * `dataclass:<Name>` — a returned record's fields with their defaults;
  * `const:Receipt.EVIDENCE_FIELDS` — the evidence set a receipt owes;
  * `codec:spool-request`, `codec:state-answer`, `codec:snapshot` — the wire
    formats and their keys, the snapshot's two-tick STALE rule included;
  * `command:init`, `command:reconcile`, `command:next` — fixed signatures;
  * `suite:contract` — `check_interface` and the cases, calls and scenarios a
    consumer runs;
  * `source:<path>` — the normalised bytes of a source file, for provenance.

Every hash is built from explicit text (`_stable`), never from `repr` of an
object, `ast.dump` or anything else whose spelling can change between Python
versions: the same tree must hash the same on 3.10 and 3.14 (E4). Hashing is done
on normalised text (UTF-8, no BOM, CRLF and CR to LF), so a checkout setting
cannot change a hash either.

**Notes** live in one file each, `docs/baseline/interface-notes/<NNNN>-<slug>.json`,
so two lanes never edit the same file and git never conflicts:

    {"hash": "<combined>", "definitions": {"table:events": "<hash>"},
     "removed": ["table:gone"], "reason": "...", "lead": "...",
     "at": "2026-12-21T00:00:00"}

The check works in both directions (E1): a definition whose hash moved must be
named by a note whose value for it is the current one, and a definition that is
gone must be named in a note's `removed` list. A note whose combined hash does
not match its own definitions, whose named definition does not exist, or whose
value is not the frozen one, the current one or a value another note names, is
refused by the check itself (E3), not only by `--note`. `--write` refuses while
a freeze file exists: the initial freeze is one act.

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
from dataclasses import MISSING, fields, is_dataclass
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import contract_suite  # noqa: E402
import interfaces  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402

PARTS = (
    "core/state_schema.py",
    "core/interfaces.py",
    "core/contract_suite.py",
)
# The control ids this module declares, read by core/control_registry.py.
CONTROLS = ("ctl-s2-if-frozen-change-note",)
FREEZE_RELATIVE = "docs/baseline/interface-freeze.json"
NOTES_RELATIVE = "docs/baseline/interface-notes"
VERSION = 3
BOM = b"\xef\xbb\xbf"
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_SLUG = re.compile(r"[^a-z0-9]+")
NL = chr(10)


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
    removed: tuple = ()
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


def _stable(value):
    """A version-independent spelling of a small value (E4).

    No `repr` of an object: strings, numbers, booleans, None, tuples, lists and
    dicts are rendered explicitly, so 3.10 and 3.14 agree.
    """
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return "s:" + value
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_stable(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(f"{_stable(key)}={_stable(value[key])}"
                              for key in sorted(value)) + "}"
    if is_dataclass(value) and not isinstance(value, type):
        # a record in a CALLS tuple hashes by its values, not by its class name
        return "d:" + type(value).__name__ + _stable(
            {field.name: getattr(value, field.name) for field in fields(value)})
    if callable(value):
        return "fn:" + str(getattr(value, "__name__", "anonymous"))
    return "o:" + type(value).__name__


def _annotation_name(annotation, depth=0):
    """A version-independent name for an annotation (E4).

    `str(annotation)` and `inspect.signature`'s own rendering differ between
    Python versions for `Optional[x]` and friends, so the name is built from the
    origin and its arguments instead.
    """
    if annotation is inspect.Parameter.empty or annotation is None:
        return ""
    if annotation is type(None):
        return "none"
    if isinstance(annotation, str):
        return annotation
    origin = getattr(annotation, "__origin__", None)
    args = getattr(annotation, "__args__", None)
    if origin is not None and isinstance(args, tuple) and args and depth < 4:
        return _annotation_name(origin, depth + 1) + "[" + ",".join(
            _annotation_name(arg, depth + 1) for arg in args) + "]"
    name = getattr(annotation, "__qualname__", None) or getattr(
        annotation, "__name__", None)
    if name:
        return str(name)
    return "opaque"


def _signature_text(func):
    """(name:annotation?, ...) with only names, no version-dependent spelling."""
    sig = inspect.signature(func)
    parts = []
    for name, param in sig.parameters.items():
        text = name
        annotation = _annotation_name(param.annotation)
        if annotation:
            text += ":" + annotation
        if param.default is not inspect.Parameter.empty:
            text += "=" + _stable(param.default)
        parts.append(text)
    returns = _annotation_name(sig.return_annotation)
    return "(" + ",".join(parts) + ")" + ("->" + returns if returns else "")


def _table_definitions():
    """One definition per table, with the indexes and triggers that name it."""
    try:
        signature = state_schema.expected_signature()
    except Exception as exc:  # a migration set that cannot build is not "frozen"
        raise FreezeRefused("migration_failed",
                            f"the schema cannot be built: "
                            f"{type(exc).__name__}: {exc}") from None
    tables = {name: sql for (kind, name), sql in signature.items()
              if kind == "table"}
    dependents = {name: [] for name in tables}
    loose = []
    for (kind, name), sql in signature.items():
        if kind == "table":
            continue
        match = re.search("\\bon\\s+(\\w+)", sql)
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
        table = state_schema.TRANSITIONS.get(kind) or {}
        text = _stable(list(words)) + _stable({state: list(targets)
                                               for state, targets in table.items()})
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
    out = {}
    for name, proto in protos.items():
        # Every *declared* method is hashed, documented or not, so a method
        # added to a protocol without its refusal list needs a note (E1).
        declared = sorted(attr for attr in vars(proto) if not attr.startswith("_"))
        lines = [name]
        for method in declared:
            lines.append(method + _signature_text(getattr(proto, method)))
        out["interface:" + name] = _hash(NL.join(lines))
        documented = interfaces.DOCUMENTED_REFUSALS[name]
        refusal_lines = ["implicit:" + _stable(sorted(
            interfaces.IMPLICIT_REFUSALS.get(name, ())))]
        for method in declared:
            refusal_lines.append(
                f"{method}:" + _stable(sorted(documented.get(method, ()))))
        for method in sorted(set(documented) - set(declared)):
            refusal_lines.append(f"orphan:{method}:"
                                 + _stable(sorted(documented[method])))
        out["refusals:" + name] = _hash(NL.join(refusal_lines))
    for name, klass in sorted(vars(interfaces).items()):
        if not is_dataclass(klass) or name.startswith("_"):
            continue
        rendered = []
        for field in fields(klass):
            if field.default is MISSING:
                default_text = "required"
            else:
                default_text = _stable(field.default)
            rendered.append(f"{field.name}:{_annotation_name(field.type)}="
                            f"{default_text}")
        out["dataclass:" + name] = _hash(name + NL + NL.join(rendered))
    out["const:Receipt.EVIDENCE_FIELDS"] = _hash(
        _stable(list(interfaces.Receipt.EVIDENCE_FIELDS)))
    for command in ("init", "reconcile", "next"):
        out["command:" + command] = _hash(
            command + _signature_text(getattr(interfaces, command)))
    return out


def _codec_definitions():
    """The wire formats a consumer reads: 4.3a item 1, inside the freeze."""
    # The keys are hashed from the bodies the writers actually build, so a
    # renamed key in a writer changes the codec and needs a note (E1).
    request_sample = state_service.request_body(
        interfaces.StateRequest("R", "sid", "v", 1), at="t")
    answer_sample = state_service.answer_body(
        interfaces.StateAnswer("R", True, answered_at="t"), at="t")
    snapshot_sample = state_service.snapshot_body({}, 1, at="t")
    spool = _stable([state_service.REQUEST_SCHEMA, list(state_service.REQUEST_KEYS),
                     sorted(request_sample),
                     state_service.SNAPSHOT_NAME, state_service.LOCK_NAME,
                     state_service.TEMP_PREFIX, state_service.ID_PATTERN.pattern])
    answer = _stable([state_service.ANSWER_SCHEMA, list(state_service.ANSWER_KEYS),
                      sorted(answer_sample)])
    snapshot = _stable([state_service.SNAPSHOT_SCHEMA,
                        list(state_service.SNAPSHOT_KEYS),
                        sorted(snapshot_sample),
                        state_service.DEFAULT_TICK_SECONDS,
                        state_service.STALE_AFTER_TICKS,
                        "STALE at two ticks",
                        "missing, zero-byte, corrupt, wrong shape, no payload, "
                        "future-dated or non-UTF-8 reads STALE with its reason"])
    return {"codec:spool-request": _hash(spool),
            "codec:state-answer": _hash(answer),
            "codec:snapshot": _hash(snapshot)}


def _source_of(func):
    """A function's body, whitespace-normalised; a missing source is a fact."""
    try:
        return " ".join(inspect.getsource(func).split())
    except (OSError, TypeError):
        return "no source"


def _suite_definitions():
    """F4: the cases, the calls *with their arguments*, and every scenario body.

    A gutted scenario, a changed argument or a loosened `check_scenarios` is a
    change to what a consumer runs, so all three are inside the freeze.
    """
    calls = [f"{call.interface}.{call.method}:{_stable(call.args)}:"
             f"{_stable(call.prepare)}:{_source_of(call.prepare)}:"
             f"{getattr(call.returns, '__name__', '')}"
             for call in contract_suite.CALLS]
    cases = [f"{case.interface}.{case.method}:{_stable(sorted(case.codes))}:"
             f"{_stable(case.args)}:{case.why}"
             for case in contract_suite.CASES]
    scenarios = [f"{scenario.interface}.{scenario.name}:"
                 f"{_stable(sorted(scenario.codes))}:"
                 f"{_source_of(scenario.run)}"
                 for scenario in contract_suite.SCENARIOS]
    text = NL.join([
        "check_interface" + _signature_text(contract_suite.check_interface),
        _source_of(contract_suite.check_interface),
        "check_scenarios" + _signature_text(contract_suite.check_scenarios),
        _source_of(contract_suite.check_scenarios),
        "check_return_types"
        + _signature_text(contract_suite.check_return_types),
        _source_of(contract_suite.check_return_types),
        "memory_connection"
        + _signature_text(contract_suite.memory_connection),
        _source_of(contract_suite.memory_connection),
        "seed" + _signature_text(contract_suite.seed),
        _source_of(contract_suite.seed),
        _stable(sorted(calls)), _stable(sorted(cases)),
        _stable(sorted(scenarios))])
    return {"suite:contract": _hash(text)}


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
    out.update(_suite_definitions())
    out.update(_source_definitions(root))
    return out


def combined(values):
    return _hash("\n".join(f"{name}\0{values[name]}" for name in sorted(values)))


GATED_PREFIXES = ("table:", "vocabulary:", "interface:", "refusals:",
                  "dataclass:", "const:", "codec:", "command:", "suite:")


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
    removed = data.get("removed", [])
    if not isinstance(named, dict) or (not named and not removed):
        raise FreezeRefused("note_definitions_missing",
                            f"{path}: a note names the definitions it covers")
    if not isinstance(removed, list) or any(not isinstance(name, str)
                                            for name in removed):
        raise FreezeRefused("note_invalid", f"{path}: removed is a list of names")
    for name, value in named.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise FreezeRefused("note_invalid",
                                f"{path}: a definition is not a name/hash pair")
    expected = combined(named) if named else _hash("")
    if not str(data.get("hash") or ""):
        raise FreezeRefused("note_hash_missing", f"{path}: no combined hash")
    if data["hash"] != expected:
        raise FreezeRefused("note_hash_mismatch",
                            f"{path}: the combined hash is not its definitions")
    return data


def _git(root, *args):
    """One git call in the tree; (returncode, text). No shell, no config."""
    import subprocess
    try:
        done = subprocess.run(["git", "-C", str(root), *args],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace")
        return done.returncode, done.stdout
    except OSError:
        return 127, ""


def notes_at_base(root, base):
    """{note file name: its bytes} as the **merge base** of HEAD and `base`.

    The merge base, not the ref's tip: a lane that has not yet rebased onto the
    integration tip is behind it by commits of its own, and comparing with the
    tip would read that lane's own notes as ones the base holds and this tree
    deleted.

    `(notes, reason)`: `notes` is None when the base cannot be read at all (no
    git, no such ref, a shallow clone), and `reason` says why — a check that
    cannot see the base says so instead of passing silently.
    """
    root = Path(root)
    code, out = _git(root, "rev-parse", "--verify", "--quiet", "%s^{commit}" % base)
    if code != 0 or not out.strip():
        return None, "the base %r cannot be resolved here" % base
    code, out = _git(root, "merge-base", "HEAD", base)
    if code != 0 or not out.strip():
        return None, ("the merge base of HEAD and %r cannot be computed here "
                      "(no shared history, or a shallow clone)"
                      % base)
    commit = out.strip()
    code, listing = _git(root, "ls-tree", "-r", "--name-only", commit, "--",
                         NOTES_RELATIVE)
    if code != 0:
        return None, "the base %r has no readable tree" % base
    found = {}
    for name in listing.splitlines():
        name = name.strip()
        if not name.endswith(".json"):
            continue
        code, body = _git(root, "show", "%s:%s" % (commit, name))
        if code != 0:
            return None, "the base %r cannot be read for %s" % (base, name)
        found[Path(name).name] = body
    return found, ""


def check_notes_against_base(root, freeze_path, base):
    """A note that exists at the base must still be there, with its coverage.

    The **coverage** is what a note is a record of: the definitions it names with
    their hashes, and the names it declares removed. A PR may add a note and may
    correct a note's prose (its reason, lead or time); it may not delete a note
    the base has, and it may not change what that note says was frozen.

    Returns (ok, code, detail): `note_removed`, `note_altered`, or `(True,
    "note_base_unknown", ...)` when the base cannot be read — a clear message,
    never a silent pass, and never a refusal the tree cannot answer.
    """
    if not base:
        return True, "note_base_unknown", "no base ref given"
    at_base, reason = notes_at_base(root, base)
    if at_base is None:
        return True, "note_base_unknown", reason
    directory = notes_dir(freeze_path)
    for name, body in sorted(at_base.items()):
        path = directory / name
        if not path.is_file():
            return False, "note_removed", (
                "%s exists at %s and was deleted; a note is a record — a change "
                "to the definitions needs its own note, not the removal of an "
                "earlier one" % (name, base))
        try:
            was = json.loads(body)
            now = json.loads(canonical_bytes(path).decode("utf-8"))
        except ValueError as exc:
            return False, "note_altered", f"{name}: not JSON any more: {exc}"
        for field in ("definitions", "removed", "hash"):
            if was.get(field) != now.get(field):
                return False, "note_altered", (
                    "%s: its %s differs from %s; a note records one change and "
                    "what it froze is not rewritten (its reason, lead or time "
                    "may be corrected)" % (name, field, base))
    return True, "note_base_ok", "%d note(s) unchanged" % len(at_base)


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


def _stamp(text):
    """A note's `at` as a naive datetime, or None when it is not that shape."""
    from datetime import datetime
    match = _TIME.match(str(text or ""))
    if not match:
        return None
    try:
        return datetime.strptime(match.group(0), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        try:
            return datetime.strptime(match.group(0)[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None


def next_note_time(freeze_path, at=None, now=None):
    """The new note's time: later than every existing note's, at least 1 s.

    A note's *name* starts with its time, so the check's "newest" is the last by
    file name — and the suffix is random. Two notes written in the same second
    would therefore be ordered by chance, which is how a lane's own note turned
    another lane's check red at random. The new note is stamped in **UTC** (lanes
    write local time and the runner writes UTC) and never at or before the newest
    note already there, so name order is write order.

    A stamp is **whole seconds**: the comparison cuts the microseconds first,
    because `now` carries them and `strftime` drops them — `15:14:50.7` is
    "later" than `15:14:50` and would be written as `15:14:50` again.
    """
    from datetime import datetime, timedelta, timezone
    newest = None
    for note in load_notes(freeze_path):
        stamp = _stamp(note.get("at"))
        if stamp is not None and (newest is None or stamp > newest):
            newest = stamp
    requested = _stamp(at) if at is not None else None
    if requested is None:
        requested = (now or (lambda: datetime.now(timezone.utc)))().replace(
            tzinfo=None)
    requested = requested.replace(microsecond=0)
    if newest is not None and requested <= newest:
        requested = newest + timedelta(seconds=1)
    return requested.strftime("%Y-%m-%dT%H:%M:%S")


def add_note(root, freeze_path, reason, lead, names=None, at=None,
             consumer_tests=(), now=None):
    """Append one note file naming the definitions it covers and removes."""
    if not str(reason or "").strip():
        raise FreezeRefused("note_reason_missing", "a change note needs a reason")
    if not str(lead or "").strip():
        raise FreezeRefused("note_lead_missing", "a change note names the lead")
    frozen = _load_freeze(freeze_path)
    if frozen is None:
        raise FreezeRefused("freeze_missing",
                            f"{freeze_path}: freeze the interfaces before noting "
                            "a change")
    current = _gated(definitions(root))
    base = frozen["definitions"]
    changed = sorted(name for name, value in current.items()
                     if base.get(name) != value)
    removed = sorted(name for name in base
                     if name.startswith(GATED_PREFIXES) and name not in current)
    wanted = sorted(names) if names else changed
    if not wanted and not removed:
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
        "removed": removed,
        "reason": str(reason).strip(),
        "lead": str(lead).strip(),
        "at": next_note_time(freeze_path, at, now),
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


def check(root, freeze_path, base=None):
    """Compare the tree with the freeze, in both directions, applying the notes.

    With `base`, the notes that commit holds must still be there unchanged: a
    PR may add a note, never delete or rewrite one.
    """
    try:
        current_all = definitions(root)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    try:
        frozen = _load_freeze(freeze_path)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    if frozen is None:
        return CheckResult(False, "freeze_missing",
                           f"{freeze_path} does not exist; freeze the tree")
    notes_ok, notes_code, notes_detail = check_notes_against_base(
        root, freeze_path, base)
    if not notes_ok:
        return CheckResult(False, notes_code, notes_detail)
    unknown = "" if notes_code == "note_base_ok" else (
        "note_base_unknown: " + notes_detail)
    try:
        notes = load_notes(freeze_path)
    except FreezeRefused as exc:
        return CheckResult(False, exc.code, str(exc))
    base_definitions = frozen["definitions"]
    current = _gated(current_all)
    changed = tuple(sorted(name for name, value in current.items()
                           if base_definitions.get(name) != value))
    removed = tuple(sorted(name for name in base_definitions
                           if name.startswith(GATED_PREFIXES)
                           and name not in current))
    if not changed and not removed:
        return CheckResult(True, "frozen", unknown)
    for note in notes:
        for name in note["definitions"]:
            if name not in current:
                return CheckResult(False, "note_unknown_definition",
                                   f"{note['_path']}: {name} does not exist",
                                   changed, removed)
        for name in note.get("removed", ()):
            if name in current:
                return CheckResult(False, "note_invalid",
                                   f"{note['_path']}: {name} is named as removed "
                                   "and still exists", changed, removed)
    newest = {}
    for note in notes:
        for name, value in note["definitions"].items():
            newest[name] = value
    covered, uncovered = [], []
    for name in changed:
        if newest.get(name) == current[name]:
            covered.append(name)
        else:
            uncovered.append(name)
    removed_uncovered = tuple(sorted(name for name in removed
                                     if not any(name in note.get("removed", ())
                                                for note in notes)))
    if uncovered or removed_uncovered:
        detail = (f"changed: {list(changed)}; removed: {list(removed)}; "
                  f"without a note: {uncovered}; removed without a note: "
                  f"{list(removed_uncovered)}. A change to the schema or an "
                  "interface needs a lead change note (docs/steps/S2.md, 'How a "
                  "change note works').")
        if unknown:
            detail += " " + unknown
        return CheckResult(False, "changed_without_note", detail, changed,
                           removed, tuple(covered))
    paths = tuple(sorted({note["_path"] for note in notes
                          if any(note["definitions"].get(name) == current[name]
                                 for name in covered)
                          or any(name in note.get("removed", ())
                                 for name in removed)}))
    detail = f"covering {list(covered)} removed {list(removed)}"
    if unknown:
        detail += " " + unknown
    return CheckResult(True, f"change_note:{len(paths)}", detail,
                       changed, removed, paths)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="the interface freeze")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--freeze", default=None)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--note", action="store_true")
    parser.add_argument("--base", default="origin/integration/s1",
                        help="the commit whose notes must still be there")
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
        result = check(root, freeze_path, base=args.base)
        payload = result._asdict()
        # The refusal carries its code under `code` as well, so a seed in
        # docs/controls/registry can name the exact one (CTL-1: a seed names an
        # exact code). `reason` stays: existing callers read it.
        payload["code"] = payload["reason"]
        print(json.dumps(payload, indent=2))
        return 0 if result.ok else 1
    parser.error("nothing to do: pass --check, --show, --write or --note")
    return 2


if __name__ == "__main__":
    sys.exit(main())
