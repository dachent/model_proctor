#!/usr/bin/env python3
"""incidents_migrate — S1b's incident store onto `control.db` (STO-4, P11).

`core/incidents.py` kept the incidents in one JSON file, and before S2 a
missing file meant "no incidents". Once `control.db` is the store in force, a
deletion would release every blocked lane, so the move is an act with a record
and four rules:

  * **The document is the one `incidents.py` reads.** Its schema
    (`bvh.incidents/v1`), its incidents list, and its rows: a missing or other
    schema is refused (`import_source_invalid`), never read as an empty store.
    A malformed row is a documented refusal with a code, never a bare
    `KeyError`, `TypeError` or `UnicodeEncodeError` from inside the import.
  * **The source is read once.** The bytes that are parsed are the bytes whose
    sha256 is recorded; the file is not read a second time for its digest, so an
    edit between two reads cannot change what is imported. Duplicate JSON keys
    are refused (they would drop a value silently), as is a file Python's own
    decoder or JSON parser refuses.
  * **One transaction.** The already-imported check, the absence of the source,
    the read, the rows, the import record and the source marker are all inside
    one `BEGIN IMMEDIATE`. A store held by another writer therefore refuses with
    the interface's own `lock_held` (`interfaces.LOCK_HELD`), two imports at once
    leave exactly one record, and a process killed between two statements leaves
    the store `unmigrated` with no rows and no record.
  * **The path is the store's, not the caller's.** `incidents.json` is derived
    from the `control.db` the connection has open (`store_path`), so an operator
    cannot migrate against a file beside some other store, and a path, a link or
    a dangling junction where the real source is not is refused.

`import_no_source` is the one way a machine that never had the JSON store gets a
migrated store: an explicit act with the owner role (the same role check as
`incidents.close`), the actor and the owner-channel source id, recorded — with
the identity recorded as **possible**, because under one login the role is a
claim the harness records, not identity it proves.

Nothing is dropped silently: unknown fields of the document and of a row, and
the close role (which `table:incidents` has no column for) are all kept in the
import record's `note`.

What this cannot tell: a file deleted *before* the import is indistinguishable
from a store that never existed. There is no marker S1b left behind, so the
default refuses and the explicit act carries who said so.

**Two open incidents on one lane and target are refused, never merged.**
`table:incidents` holds one open row per pair, so importing both would lose one
of them and a close of the survivor would unblock the lane while its sibling
was open at import. The import refuses the source (`import_open_pair_duplicate`)
and names both ids; the owner closes one in the JSON store and imports again.
A *closed* row and an open one on the same pair are both held and both import:
closed rows are inserted first, so their order in the source does not matter.

The source is the store's own `incidents.json`, beside the `control.db` the
connection has open: `path` may name it, and nothing else (the import is not a
tool for loading a file from elsewhere).

Held once, and why: `core/incidents.py` was outside the approved S2 scope, so its
call sites were not routed here when this module landed (the owner's ruling was
open, AUT-4). The owner ruled on 2026-12-24 ("Yes, allow it") and step
`S2-P11-B` routed them: the gates and the two writers live in
`core/incidents_store.py`, and `core/incidents.py` routes to them. A hit recorded
while the marker is still `unmigrated` is written to `incidents.json` under the
store's write lock, so an import running at that moment either carries the row or
the row was written to `control.db` — never both, never neither.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
import uuid
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import incidents  # noqa: E402  (the format, the role and the assurance word)
import incidents_store as store  # noqa: E402  (the one store and its writer)
import interfaces as ifc  # noqa: E402  (one refusal vocabulary: LOCK_HELD)
import state_schema as schema  # noqa: E402

SCHEMA = incidents.SCHEMA
JSON = "json"
NO_SOURCE = "no_source"

DOCUMENT_KEYS = ("schema", "incidents")
ROW_FIELDS = ("schema", "id", "lane", "session", "target", "rules", "status",
              "opened_at", "opened_by", "closed", "closed_at", "close_record",
              "close_source_id", "close_channel")
CLOSE_FIELDS = ("closed_at", "close_record", "close_source_id")
CLOSED_KEYS = ("at", "record", "source_id", "role", "channel")

_IMPORT_COLUMNS = ("id", "at", "source", "path", "sha256", "imported", "skipped",
                   "merged", "note")


class _DuplicateKey(ValueError):
    """Two keys of one object: JSON keeps the last, which loses the first."""


def _now(at=None):
    return str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")


def _refused(code, detail):
    raise store.ImportRefused(code, detail)


# ---------------------------------------------------------------------------
# The store's own incidents.json
# ---------------------------------------------------------------------------

def store_path(conn):
    """The incidents.json beside the control.db this connection has open."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error as exc:
        raise store.StoreUnreadable(f"{type(exc).__name__}: {exc}") from None
    for row in rows:
        if row[1] == "main" and row[2]:
            return incidents.store_path(Path(row[2]).parent)
    return None


def _same_path(one, other):
    return (os.path.normcase(os.path.abspath(str(one)))
            == os.path.normcase(os.path.abspath(str(other))))


def _resolve(conn, path, derived_only=False):
    """The source path: the store's own, or the fixture the caller names."""
    derived = store_path(conn)
    if derived_only or path is None:
        if derived is None:
            _refused("import_store_unnamed",
                     "the store has no file, so there is no incidents.json "
                     "beside it; name a file-backed control.db")
        if path is None:
            return derived
        if not isinstance(path, (str, Path)) or not str(path).strip():
            _refused("import_path_not_the_store",
                     f"{path!r} is not the incidents.json beside the store")
        if not _same_path(path, derived):
            _refused("import_path_not_the_store",
                     f"{path} is not the incidents.json beside the store "
                     f"({derived}); the path is derived, never supplied")
        return derived
    return Path(path)


def _is_reparse(info):
    return bool(getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(info.st_mode)


def _path_state(path):
    """'present' or 'absent'; a link, a junction or a bad parent refuses."""
    path = Path(path)
    parent = path.parent
    try:
        parent_info = os.lstat(str(parent))
    except FileNotFoundError:
        _refused("import_source_parent", f"{parent}: the parent does not exist")
    except NotADirectoryError:
        _refused("import_source_parent", f"{parent}: the parent is not a directory")
    except OSError as exc:
        _refused("import_source_unreadable",
                 f"{parent}: {type(exc).__name__}: {exc}")
    if _is_reparse(parent_info):
        _refused("import_source_link",
                 f"{parent}: the parent is a link or a junction")
    if not stat.S_ISDIR(parent_info.st_mode):
        _refused("import_source_parent", f"{parent}: the parent is not a directory")
    try:
        info = os.lstat(str(path))
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError as exc:
        _refused("import_source_unreadable", f"{path}: {type(exc).__name__}: {exc}")
    if _is_reparse(info):
        _refused("import_source_link", f"{path}: a link or a junction is not a source")
    if stat.S_ISDIR(info.st_mode):
        _refused("import_source_invalid", f"{path}: a directory is not a source")
    return "present"


def _require_absent(path):
    """The recorded no-source act: something at the path means "there is one"."""
    if _path_state(path) == "present":
        _refused("import_source_present",
                 f"{path}: a source is at this path, so 'no source existed' is "
                 f"not true")


def _read_bytes(path):
    """The source's bytes, read once, or a typed refusal."""
    if _path_state(path) == "absent":
        _refused("import_source_missing", f"{path}: no incident store to import")
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        _refused("import_source_unreadable", f"{path}: {type(exc).__name__}: {exc}")


def _unique(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise _DuplicateKey(str(key))
        seen[key] = value
    return seen


def _parse(raw, path):
    """The document from exactly these bytes: strict UTF-8, no duplicate keys."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        _refused("import_source_unreadable",
                 f"{path}: not UTF-8 (byte {exc.start}): the store's own reader "
                 f"would refuse it too")
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except _DuplicateKey as exc:
        _refused("import_source_duplicate_key",
                 f"{path}: {exc} appears twice in one object; the last would win")
    except RecursionError:
        _refused("import_source_too_deep", f"{path}: nested too deeply to read")
    except ValueError as exc:
        _refused("import_source_unreadable",
                 f"{path}: not JSON the store's reader accepts: {exc}")


def _encodable(text):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _text(value):
    return type(value) is str and bool(value.strip()) and _encodable(value)


def _close_fields(row, incident_id):
    """The flat close columns of a closed source row, refusing a disagreement."""
    nested = row.get("closed") if isinstance(row.get("closed"), dict) else {}
    pairs = {"closed_at": nested.get("at"),
             "close_record": nested.get("record"),
             "close_source_id": nested.get("source_id")}
    out = {}
    for name in CLOSE_FIELDS:
        flat = row.get(name)
        if flat is not None and type(flat) is not str:
            _refused("import_row_invalid", f"row {incident_id!r}: {name} is not text")
        if flat and pairs[name] and str(flat) != str(pairs[name]):
            _refused("import_row_mismatch",
                     f"row {incident_id!r}: {name} is {flat!r} in the row and "
                     f"{pairs[name]!r} in its close record")
        out[name] = flat or pairs[name]
    missing = [name for name, value in out.items() if not value]
    if missing:
        _refused("import_row_invalid",
                 f"row {incident_id!r}: a closed incident needs {missing} from "
                 f"its source; the table does not store a close without them")
    return out


def _row(index, row):
    """One source row as the table holds it, plus what it carries that it cannot."""
    if not isinstance(row, dict):
        _refused("import_row_invalid", f"row #{index} is not an object")
    incident_id = row.get("id")
    if not _text(incident_id):
        _refused("import_row_invalid",
                 f"row #{index}: id must be non-empty text")
    unknown = sorted(set(row) - set(ROW_FIELDS))
    for name in ("lane", "target", "opened_at"):
        if not _text(row.get(name)):
            _refused("import_row_invalid",
                     f"row {incident_id!r}: {name} must be non-empty text")
    status = row.get("status")
    if type(status) is not str or status not in schema.INCIDENT_STATUS:
        _refused("import_row_status_unknown",
                 f"row {incident_id!r}: status {status!r} is not one of "
                 f"{list(schema.INCIDENT_STATUS)}")
    session = row.get("session")
    if session is not None and not (type(session) is str and _encodable(session)):
        _refused("import_row_invalid", f"row {incident_id!r}: session is not text")
    opened_by = row.get("opened_by")
    if opened_by is not None and not (type(opened_by) is str and _encodable(opened_by)):
        _refused("import_row_invalid", f"row {incident_id!r}: opened_by is not text")
    rules = row.get("rules")
    if rules is None:
        rules_text = "[]"
    elif type(rules) is str and _encodable(rules):
        rules_text = rules
    elif type(rules) is list and all(_text(rule) or rule == "" for rule in rules):
        rules_text = json.dumps(rules)
    else:
        _refused("import_row_invalid",
                 f"row {incident_id!r}: rules must be text or a list of text")
    closed = row.get("closed")
    if closed is not None and not isinstance(closed, dict):
        _refused("import_row_invalid",
                 f"row {incident_id!r}: closed must be an object or null")
    if isinstance(closed, dict):
        unknown.extend("closed." + name for name in
                       sorted(set(closed) - set(CLOSED_KEYS)))
        for name in ("at", "record", "source_id"):
            if not _text(closed.get(name)):
                _refused("import_row_invalid",
                         f"row {incident_id!r}: the close record needs {name}")
        for name in ("role", "channel"):
            value = closed.get(name)
            if value is not None and not (type(value) is str and _encodable(value)):
                _refused("import_row_invalid",
                         f"row {incident_id!r}: closed.{name} is not text")
        if status != "closed":
            _refused("import_row_invalid",
                     f"row {incident_id!r}: an open incident carries a close record")
    hit_id = row.get("hit_id")
    if hit_id is not None and not (type(hit_id) is str and _text(hit_id)):
        _refused("import_row_invalid",
                 f"row {incident_id!r}: hit_id must be non-empty text")
    # the row is imported under its effective id: a repeat hit's own id, which is
    # the id `incidents.open_incident` returned for it (lead ruling, 2026-12-24)
    normalised = {"id": str(hit_id or incident_id), "lane": row["lane"],
                  "session": session, "target": row["target"],
                  "rules": rules_text, "status": status,
                  "opened_at": row["opened_at"], "opened_by": opened_by,
                  "closed_at": None, "close_record": None,
                  "close_source_id": None, "close_channel": None}
    role = None
    if status == "closed":
        normalised.update(_close_fields(row, incident_id))
        role = (closed or {}).get("role")
        channel = (closed or {}).get("channel") or row.get("close_channel")
        if channel is not None:
            if not (type(channel) is str and _encodable(channel)):
                _refused("import_row_invalid",
                         f"row {incident_id!r}: the close channel is not text")
            normalised["close_channel"] = channel
    return normalised, unknown, role


def _document(document, path):
    """The document's rows and the parts of it the table cannot hold."""
    if not isinstance(document, dict):
        _refused("import_source_invalid",
                 f"{path}: not an object with a schema and an incidents list")
    if document.get("schema") != SCHEMA:
        _refused("import_source_invalid",
                 f"{path}: schema {document.get('schema')!r} is not {SCHEMA!r}, "
                 f"which is the one the store reads")
    rows = document.get("incidents")
    if not isinstance(rows, list):
        _refused("import_source_invalid",
                 f"{path}: not an object with a schema and an incidents list")
    unknown_document = sorted(set(document) - set(DOCUMENT_KEYS))
    unknown_row_fields = set()
    seen_ids = set()
    close_roles = {}
    open_pairs = {}
    out = []
    for index, row in enumerate(rows):
        normalised, unknown, role = _row(index, row)
        if normalised["id"] in seen_ids:
            _refused("import_row_invalid",
                     f"{path}: two rows share the id {normalised['id']!r}")
        seen_ids.add(normalised["id"])
        unknown_row_fields.update(unknown)
        if role is not None:
            close_roles[normalised["id"]] = role
        if normalised["status"] == "open":
            pair = (normalised["lane"], normalised["target"])
            if pair in open_pairs:
                _refused(
                    "import_open_pair_duplicate",
                    f"{path}: rows {open_pairs[pair]!r} and "
                    f"{normalised['id']!r} are both open on lane "
                    f"{normalised['lane']!r}, target {normalised['target']!r}; "
                    f"the table holds one open incident per pair, so the owner "
                    f"closes one in the JSON store and imports again")
            open_pairs[pair] = normalised["id"]
        out.append(normalised)
    return out, {"unknown_document_keys": unknown_document,
                 "unknown_row_fields": sorted(unknown_row_fields),
                 "close_roles": close_roles}


# ---------------------------------------------------------------------------
# One transaction, one record
# ---------------------------------------------------------------------------

def _require_tables(conn):
    try:
        schema.require_tables(conn, schema.REQUIRED_TABLES["sto-4"])
    except sqlite3.Error as exc:
        raise store.StoreUnreadable(f"{type(exc).__name__}: {exc}") from None


def _source_marker(conn):
    try:
        return store.source(conn)
    except schema.IncidentsUnmigrated as exc:
        raise store.ImportRefused("import_store_unreadable", str(exc)) from None


def _require_not_imported(conn, path):
    if _source_marker(conn) == "control.db":
        raise store.ImportAlreadyDone(path)


def _begin(conn):
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        _refused(ifc.LOCK_HELD,
                 f"another writer holds the store: {type(exc).__name__}: {exc}")


def _commit(conn):
    conn.execute("COMMIT")


def _rollback(conn):
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _insert(conn, rows):
    """Insert the rows, closed ones first, so a pair may be closed and open."""
    for row in sorted(rows, key=lambda item: 0 if item["status"] == "closed"
                      else 1):
        try:
            store._insert_incident(conn, row)
        except sqlite3.IntegrityError as exc:
            _refused("import_row_invalid", f"row {row['id']!r}: {exc}")


def _write_record(conn, source, path, sha256, imported, skipped, merged, note,
                  at):
    identifier = "IMP-" + uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO incident_imports(id, at, source, path, sha256, imported, "
        "skipped, merged, note) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (identifier, _now(at), source, str(path), sha256, imported, skipped,
         merged, json.dumps(note, sort_keys=True)))
    return identifier


def imports(conn):
    """Every import record, in order; [] is a store nothing has migrated yet."""
    _require_tables(conn)
    try:
        rows = conn.execute(
            "SELECT %s FROM incident_imports ORDER BY at, id"
            % ", ".join(_IMPORT_COLUMNS)).fetchall()
    except sqlite3.Error as exc:
        raise store.StoreUnreadable(f"{type(exc).__name__}: {exc}") from None
    out = []
    for row in rows:
        record = dict(row)
        try:
            record["import_note"] = json.loads(record.get("note") or "{}")
        except ValueError:
            record["import_note"] = {}
        out.append(record)
    return out


def last_import(conn):
    """The import record in force, or None before the store is migrated."""
    rows = imports(conn)
    return rows[-1] if rows else None


def import_json(conn, path=None, at=None):
    """Import S1b's JSON store and return the recorded row.

    `path` is a fixture's path or None for the store's own `incidents.json`.
    Every check and every write is inside one `BEGIN IMMEDIATE`, so two imports
    at once leave one record, a writer holding the store refuses, and a process
    killed between two statements leaves the store unmigrated.
    """
    source_path = _resolve(conn, path, derived_only=True)
    _require_tables(conn)
    _begin(conn)
    try:
        _require_not_imported(conn, source_path)
        raw = _read_bytes(source_path)
        digest = hashlib.sha256(raw).hexdigest()
        document = _parse(raw, source_path)
        rows, note = _document(document, source_path)
        _insert(conn, rows)
        note["kind"] = "json"
        _write_record(conn, JSON, source_path, digest, len(rows), 0, 0, note,
                      at)
        schema.set_incidents_source(conn, "control.db")
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return last_import(conn)


def import_no_source(conn, path=None, *, actor, source_id, role="agent",
                     reason=None, at=None):
    """Record that no JSON store ever existed here, and migrate the store.

    This is the only way a machine without `incidents.json` gets a migrated
    store: the default import refuses, and the lanes stay blocked until someone
    says, on the record, that there was nothing to import. The role check is
    `incidents.close`'s — only the owner role may say it — and the record says
    the identity is only `possible`, because under one login the role is a
    claim the harness records, not identity it proves.
    """
    source_path = _resolve(conn, path, derived_only=True)
    _require_tables(conn)
    _begin(conn)
    try:
        _require_not_imported(conn, source_path)
        _require_absent(source_path)
        if role != incidents.ROLE_OWNER:
            _refused("owner_role_required",
                     f"only the owner role records that no source existed, not "
                     f"{role!r}")
        if not _text(actor) or not _text(source_id):
            _refused("import_record_incomplete",
                     "a no-source import names its actor and the owner-channel "
                     "source id")
        if reason is not None and not (type(reason) is str and _encodable(reason)):
            _refused("import_record_incomplete", "the reason must be text")
        note = {"kind": NO_SOURCE, "statement": "no source existed",
                "path": str(source_path), "derived_path": True,
                "actor": actor, "source_id": source_id, "role": role,
                "channel": incidents.OWNER_CHANNEL_ASSURANCE,
                "assurance": (f"{incidents.OWNER_CHANNEL_ASSURANCE}: one login, "
                              f"so the owner role is recorded, not proven"),
                "reason": (reason or "not stated").strip()}
        _write_record(conn, NO_SOURCE, source_path, None, 0, 0, 0, note, at)
        schema.set_incidents_source(conn, "control.db")
        _require_absent(source_path)   # the source may have appeared meanwhile
        _commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    return last_import(conn)


def source_state(conn, path=None):
    """What became of the source the store was migrated from.

    `not_imported`, `no_source`, `missing`, `unreadable`, `changed` or
    `unchanged`. Only `unchanged` says the file still is what was imported; a
    deletion is `missing`, and a record this module cannot read refuses rather
    than answering.
    """
    _require_tables(conn)
    marker = _source_marker(conn)
    if marker != "control.db":
        return "not_imported"
    record = last_import(conn)
    if record is None:
        _refused("import_record_missing",
                 "the store says it is migrated and carries no import record")
    if record["source"] == NO_SOURCE:
        return NO_SOURCE
    if record["source"] != JSON:
        _refused("import_record_unknown",
                 f"source {record['source']!r} is not one this import writes")
    if not record["sha256"]:
        return "unreadable"
    source_path = _resolve(conn, path) if path is not None else record["path"]
    try:
        raw = Path(source_path).read_bytes()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if hashlib.sha256(raw).hexdigest() != record["sha256"]:
        return "changed"
    return "unchanged"
