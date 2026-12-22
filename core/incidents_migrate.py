#!/usr/bin/env python3
"""incidents_migrate — S1b's incident store onto `control.db` (STO-4, P11).

`core/incidents.py` keeps the incidents in one JSON file, and before S2 a
missing file meant "no incidents". Once `control.db` is the store in force that
reading releases every blocked lane on a deletion, so the move is an act with a
record and three refusal rules:

  * **A missing source refuses.** `import_json` on a path that is not there
    raises `import_source_missing`; the store stays `unmigrated`, every read
    refuses and every lane stays blocked. Nothing reads the absence as empty.
  * **The source is recorded, once.** The import records the source's path, its
    sha256, and the counts; a second import refuses even when the file has since
    been deleted, and `source_state` reports a *deleted* or *changed* source as
    such — never as nothing. `incidents_store` is the one writer of the rows and
    the marker (one transaction); this module is the driver and adds no second
    store, no second reader and no second marker.
  * **A machine that never had a source migrates by an explicit act.**
    `import_no_source` records "no source existed" with the actor and the
    owner-channel source id that said so. It refuses when something is at the
    path, when the path cannot be read, when the store is already migrated, and
    without both names.

What this cannot tell: a file deleted *before* the import is indistinguishable
from a store that never existed. There is no marker S1b left behind, so the
harness does not guess; the default refuses, and the explicit act carries who
said so, which is what the record can say. That limit is the reason the act is
recorded and not a convenience.

Held, and why: `core/incidents.py` is outside the approved S2 scope, so its
call sites are not routed here yet (the owner's ruling is open, AUT-4). The
import lands, and the gate in `core/outbound_gate.py` asks this store.

Known gap, carried to the lead: a *closed* incident can still be edited or
deleted. The guard for that is a change to `table:incidents` in the frozen
schema, and this lane may not write a change note; the exact definition and the
smallest change are in the lane report ("Needs lead or owner").

Stdlib only, Python 3.10.
"""
import hashlib
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import incidents_store as store  # noqa: E402  (the one store and its writer)
import state_schema as schema  # noqa: E402

NO_SOURCE = "no_source"
JSON = "json"

_IMPORT_COLUMNS = ("id", "at", "source", "path", "sha256", "imported", "skipped",
                   "merged", "note")


def _now(at=None):
    return str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")


def _require_tables(conn):
    try:
        schema.require_tables(conn, schema.REQUIRED_TABLES["sto-4"])
    except sqlite3.Error as exc:
        raise store.StoreUnreadable(f"{type(exc).__name__}: {exc}") from None


def _source_marker(conn):
    """The recorded incident source, refusing a marker it cannot read.

    A store with no marker, or with a value outside the closed list, is not a
    store this import can reason about: it refuses rather than assuming the
    store is fresh.
    """
    try:
        return store.source(conn)
    except schema.IncidentsUnmigrated as exc:
        raise store.ImportRefused("import_store_unreadable", str(exc)) from None


def _require_not_imported(conn, path):
    if _source_marker(conn) == "control.db":
        raise store.ImportAlreadyDone(path)


def _source_rows(path):
    """The store's own reader, so the format is parsed in exactly one place.

    `incidents_store._read_source` is the reader that decides what a source row
    is (a missing file, an unreadable one, a wrong shape and a row without an
    id are its refusals); this module does not parse the format a second time,
    and `mark_imported` compares every row handed to it with that same source.
    """
    return store._read_source(path)


def _digest(path):
    """The source's sha256, so a changed file is found later."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise store.ImportRefused(
            "import_source_unreadable",
            f"{path}: {type(exc).__name__}: {exc}") from None


# S1b's store keeps a close in one nested object (`row["closed"]`), and the
# table keeps three columns. The import translates one into the other, from the
# source's own fields and nothing else: a closed incident whose record cannot be
# rebuilt is not importable, because the table's CHECK refuses a closed row with
# no time, record and source, and inventing one would forge the owner's record.
_CLOSE_FIELDS = ("closed_at", "close_record", "close_source_id")


def _close_fields(row):
    """The flat close columns of a closed source row, refusing a disagreement."""
    nested = row.get("closed") if isinstance(row.get("closed"), dict) else {}
    pairs = {"closed_at": nested.get("at"),
             "close_record": nested.get("record"),
             "close_source_id": nested.get("source_id")}
    out = {}
    for name in _CLOSE_FIELDS:
        flat = row.get(name)
        if flat and pairs[name] and str(flat) != str(pairs[name]):
            raise store.ImportRefused(
                "import_row_mismatch",
                f"row {row.get('id')!r}: {name} is {flat!r} in the row and "
                f"{pairs[name]!r} in its close record")
        out[name] = flat or pairs[name]
    return out


def _normalised(row):
    """One source row as the table stores it; a closed row carries its record."""
    row = dict(row)
    if row.get("status") == "closed":
        fields = _close_fields(row)
        missing = [name for name, value in fields.items() if not value]
        if missing:
            raise store.ImportRefused(
                "import_row_invalid",
                f"row {row.get('id')!r}: a closed incident needs {missing} "
                "from its source; the table does not store a close without them")
        row.update(fields)
    return row


def _require_absent(path):
    """The recorded no-source act: something at the path means "there is one"."""
    try:
        os.lstat(str(path))
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        raise store.ImportRefused(
            "import_source_unreadable",
            f"{path}: {type(exc).__name__}: {exc}") from None
    raise store.ImportRefused(
        "import_source_present",
        f"{path}: a source is at this path, so 'no source existed' is not true")


def _non_empty(value):
    return isinstance(value, str) and bool(value.strip())


def imports(conn):
    """Every import record, in order; [] is a store nothing has migrated yet."""
    _require_tables(conn)
    try:
        rows = conn.execute(
            "SELECT %s FROM incident_imports ORDER BY at, id"
            % ", ".join(_IMPORT_COLUMNS)).fetchall()
    except sqlite3.Error as exc:
        raise store.StoreUnreadable(f"{type(exc).__name__}: {exc}") from None
    return [dict(row) for row in rows]


def last_import(conn):
    """The import record in force, or None before the store is migrated."""
    rows = imports(conn)
    return rows[-1] if rows else None


def import_json(conn, path, at=None):
    """Import S1b's JSON store at `path` and return the recorded row.

    `incidents.store_path(state_dir)` gives the path the harness writes
    (`<state>/incidents.json`); the caller names it so a fixture and the real
    store read the same way. The rows, the record and the marker land in one
    transaction inside `incidents_store.mark_imported`, or nothing lands.
    """
    _require_tables(conn)
    _require_not_imported(conn, path)
    source_rows = _source_rows(path)
    rows = [_normalised(row) for row in source_rows]
    digest = _digest(path)
    store.mark_imported(conn, len(rows), path, rows=rows, sha256=digest, at=at)
    return last_import(conn)


def import_no_source(conn, path, actor, source_id, reason=None, at=None):
    """Record that no JSON store ever existed here, and migrate the store.

    This is the only way a machine without `incidents.json` gets a migrated
    store: the default import refuses, and the lanes stay blocked until someone
    says, on the record, that there was nothing to import. `actor` and
    `source_id` are that statement (the role and the owner-channel id), and both
    are required; nothing here decides whether the statement is true.
    """
    _require_tables(conn)
    _require_not_imported(conn, path)
    _require_absent(path)
    if not _non_empty(actor) or not _non_empty(source_id):
        raise store.ImportRefused(
            "import_record_incomplete",
            "a no-source import names its actor and the owner-channel source id")
    note = (f"no source existed at {path}; actor={actor}; source_id={source_id}; "
            f"reason={(reason or 'not stated').strip()}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO incident_imports(id, at, source, path, sha256, "
            "imported, skipped, merged, note) VALUES(?, ?, ?, ?, NULL, 0, 0, 0, "
            "?)",
            ("IMP-" + uuid.uuid4().hex[:12], _now(at), NO_SOURCE, str(path), note))
        schema.set_incidents_source(conn, "control.db")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return last_import(conn)


def source_state(conn, path):
    """What became of the source the store was migrated from.

    `not_imported` (nothing has migrated the store), `no_source` (the recorded
    act), `missing`, `unreadable`, `changed` or `unchanged`. Only `unchanged`
    says the file still is what was imported; a deletion is `missing`, and a
    record this module cannot read refuses rather than answering.
    """
    _require_tables(conn)
    marker = _source_marker(conn)
    if marker != "control.db":
        return "not_imported"
    record = last_import(conn)
    if record is None:
        raise store.ImportRefused(
            "import_record_missing",
            "the store says it is migrated and carries no import record")
    if record["source"] == NO_SOURCE:
        return NO_SOURCE
    if record["source"] != JSON:
        raise store.ImportRefused(
            "import_record_unknown",
            f"source {record['source']!r} is not one this import writes")
    if not record["sha256"]:
        return "unreadable"
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if hashlib.sha256(raw).hexdigest() != record["sha256"]:
        return "changed"
    return "unchanged"
