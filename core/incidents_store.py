#!/usr/bin/env python3
"""incidents_store — the incident store in `control.db`, fail-closed (STO-4).

S1b's `incidents.json` may be missing, and before this file that read as "no
incidents". Once `control.db` exists the incident source is a recorded fact, and
the difference matters: deleting a JSON file would otherwise release every
blocked lane. So:

  * a new store records `incidents_source = unmigrated`, and every read refuses
    with `IncidentsUnmigrated` until the import has run;
  * **the import is one transaction**: the incident rows, the import record and
    the source marker land together or not at all, and the number claimed must
    equal the number of rows actually present, or nothing lands and the store
    stays `unmigrated`;
  * a migrated store with no open rows is "no incidents" — the legitimate empty
    answer;
  * any error reading the store refuses (a typed error) and `lane_blocked`
    answers blocked: a closed connection, a corrupt file or a missing table is
    never "no incident".

S1b's store holds the same target for two lanes; both import, and both lanes
stay blocked, because an open incident is unique on (lane, target) and not on
the target alone.

The exceptions are S1b's own (`incidents.LaneBlocked`, `CustodyRefused`) so a
caller that switches from the JSON store changes one import and nothing else.

P11 imports `incidents.json` and routes `incidents.py`'s call sites here; the
gate below is what it must keep. Until then this is PARTIAL: the store is
faithful, the migration has not run.

Stdlib only, Python 3.10.
"""
import json
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import incidents  # noqa: E402  (S1b's exception types)
import state_schema as schema  # noqa: E402


class ImportAlreadyDone(RuntimeError):
    """The JSON store has already been imported; a second import would double it."""

    def __init__(self, path):
        self.path = str(path)
        super().__init__(f"the incident store was already imported into "
                         f"{self.path}; a second import is refused")


class ImportRefused(ValueError):
    """An import whose claim does not match what is present; nothing landed."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail or ''}".strip())


class StoreUnreadable(RuntimeError):
    """The incident store could not be read. Never "no incident"."""

    def __init__(self, detail=None):
        self.detail = detail
        super().__init__(f"incidents_store_unreadable: {detail or ''}".strip())


def read_source(path):
    """S1b's JSON store at `path`, as its list of rows.

    Public because a migration tool (P11) and a doctor read the same store the
    import reads, and neither should reach a private helper. A missing or
    unreadable source raises `ImportRefused` (never an empty list).
    """
    return _read_source(path)


def _read_source(path):
    """S1b's JSON store at `path`; a missing or unreadable one refuses (F6)."""
    path = Path(path)
    if not path.exists():
        raise ImportRefused("import_source_missing",
                            f"{path}: no incident store to import")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise ImportRefused("import_source_unreadable",
                            f"{path}: {type(exc).__name__}: {exc}") from None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ImportRefused("import_source_unreadable",
                            f"{path}: truncated or invalid JSON: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("incidents"), list):
        raise ImportRefused("import_source_invalid",
                            f"{path}: not an object with an incidents list")
    for row in data["incidents"]:
        if not isinstance(row, dict) or not row.get("id"):
            raise ImportRefused("import_source_invalid",
                                f"{path}: a row without an id")
    return data["incidents"]


def _class_of(row):
    """'open' or 'closed' for a source row; an unknown word counts as open."""
    return "closed" if row.get("status") == "closed" else "open"


def open_store(path, create=False):
    """Open the control store for incident reads; refuse anything unreadable."""
    return schema.open_control(path, create=create)


def source(conn):
    """The recorded incident source; an unknown value refuses."""
    try:
        return schema.incidents_source(conn)
    except sqlite3.Error as exc:
        raise StoreUnreadable(f"{type(exc).__name__}: {exc}") from None


def _require_tables(conn):
    try:
        schema.require_tables(conn, schema.REQUIRED_TABLES["sto-4"])
    except sqlite3.Error as exc:
        raise StoreUnreadable(f"{type(exc).__name__}: {exc}") from None


def _rules_text(rules):
    """S1b's store holds a list; the column holds its JSON text."""
    if rules is None:
        return "[]"
    if isinstance(rules, str):
        return rules
    return json.dumps(list(rules))


def _insert_incident(conn, row):
    conn.execute(
        "INSERT INTO incidents(id, lane, session, target, rules, status, "
        "opened_at, opened_by, closed_at, close_record, close_source_id, "
        "close_channel) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (row["id"], row["lane"], row.get("session"), row["target"],
         _rules_text(row.get("rules")), row.get("status") or "open",
         row["opened_at"], row.get("opened_by"), row.get("closed_at"),
         row.get("close_record"), row.get("close_source_id"),
         row.get("close_channel")))


def mark_imported(conn, imported, path, rows=None, skipped=0, sha256=None,
                  at=None):
    """Import the JSON rows, the import record and the marker in one transaction.

    `imported` is the number claimed. The rows are the ones given, or the
    source's own when `rows` is None; the claim must equal the rows present, and
    every source row this import does not carry must be counted in `skipped`, or
    nothing lands and the store stays `unmigrated` (A2, F6). Each row is compared
    with the source it names — lane, target and open/closed — because a row that
    rewrites the incident it claims to copy is not an import.

    Two source rows that name the same open (lane, target) are one incident in
    `control.db`; the second merges into the first and the merged count records
    it (S1b's store may hold the same target twice, under two lanes or twice).
    """
    _require_tables(conn)
    if source(conn) == "control.db":
        raise ImportAlreadyDone(path)
    if (not isinstance(imported, int) or isinstance(imported, bool)
            or imported < 0):
        raise ImportRefused("import_count_invalid",
                            f"{imported!r} is not a count")
    if not isinstance(skipped, int) or isinstance(skipped, bool) or skipped < 0:
        raise ImportRefused("import_count_invalid", f"skipped {skipped!r}")
    source_rows = _read_source(path)
    by_id = {row["id"]: row for row in source_rows}
    if len(by_id) != len(source_rows):
        raise ImportRefused("import_source_invalid",
                            f"{path}: two rows share one id")
    given = list(source_rows if rows is None else rows)
    if len(given) != imported:
        raise ImportRefused(
            "import_rows_mismatch",
            f"claimed {imported}, {len(given)} row(s) given; nothing landed")
    if imported + skipped != len(source_rows):
        raise ImportRefused(
            "import_count_mismatch",
            f"claimed {imported} imported + {skipped} skipped, the source holds "
            f"{len(source_rows)}")
    for row in given:
        original = by_id.get(row.get("id"))
        if original is None:
            raise ImportRefused("import_row_unknown",
                                f"row {row.get('id')!r} is not in the source")
        for field in ("lane", "target"):
            if str(row.get(field)) != str(original.get(field)):
                raise ImportRefused(
                    "import_row_mismatch",
                    f"row {row['id']}: {field} {row.get(field)!r} is not the "
                    f"source's {original.get(field)!r}")
        if _class_of(row) != _class_of(original):
            raise ImportRefused(
                "import_row_mismatch",
                f"row {row['id']}: status {row.get('status')!r} is not the "
                f"source's {original.get('status')!r}")
        if str(row.get("status") or "open") not in schema.INCIDENT_STATUS:
            # an unknown status is not closed, so it cannot be skipped; and the
            # incident table has no word for it, so it cannot be stored either
            raise ImportRefused(
                "import_row_status_unknown",
                f"row {row['id']}: status {row.get('status')!r} is not one of "
                f"{list(schema.INCIDENT_STATUS)}")
    imported_ids = {row.get("id") for row in given}
    open_missing = [row["id"] for row in source_rows
                    if _class_of(row) == "open" and row["id"] not in imported_ids]
    if open_missing:
        raise ImportRefused(
            "import_skips_open_incident",
            f"{len(open_missing)} open incident(s) would be skipped "
            f"({open_missing[:3]}); an open incident must be imported")
    merged = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in given:
            held = conn.execute(
                "SELECT id FROM incidents WHERE lane=? AND target=? "
                "AND status='open'", (row["lane"], row["target"])).fetchone()
            if held is not None and _class_of(row) == "open":
                merged += 1
                continue
            try:
                _insert_incident(conn, row)
            except (sqlite3.IntegrityError, KeyError) as exc:
                raise ImportRefused("import_row_invalid",
                                    f"row {row.get('id')!r}: {exc}") from None
        present = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        if present + merged != imported:
            raise ImportRefused(
                "import_rows_mismatch",
                f"claimed {imported}, present {present} (+{merged} merged); "
                "the import landed nothing")
        conn.execute(
            "INSERT INTO incident_imports(id, at, source, path, sha256, "
            "imported, skipped, merged, note) VALUES(?, ?, 'json', ?, ?, ?, ?, "
            "?, NULL)",
            ("IMP-" + uuid.uuid4().hex[:12],
             at or time.strftime("%Y-%m-%dT%H:%M:%S"), str(path), sha256,
             imported, skipped, merged))
        schema.set_incidents_source(conn, "control.db")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return source(conn)


def open_incidents(conn, lane=None):
    """Every open incident, or a typed refusal when the store is not in force."""
    _require_tables(conn)
    schema.require_incidents_source(conn)
    try:
        rows = conn.execute(
            "SELECT id, lane, session, target, rules, status, opened_at "
            "FROM incidents WHERE status='open' ORDER BY opened_at, id"
        ).fetchall()
    except sqlite3.Error as exc:
        raise StoreUnreadable(f"{type(exc).__name__}: {exc}") from None
    found = [dict(row) for row in rows]
    if lane is not None:
        found = [row for row in found if row["lane"] == str(lane)]
    return found


def lane_blocked(conn, lane):
    """True when the lane is blocked — any error blocks, none reads as clear."""
    try:
        return bool(open_incidents(conn, lane=lane))
    except (schema.IncidentsUnmigrated, schema.SchemaRefused, StoreUnreadable,
            sqlite3.Error):
        return True


def lane_blocked_path(path, lane):
    """The same question against a store path; a store that will not open blocks."""
    try:
        conn = open_store(path)
    except (schema.SchemaRefused, sqlite3.Error):
        return True
    try:
        return lane_blocked(conn, lane)
    finally:
        conn.close()


def require_lane(conn, lane):
    """Refuse a lane with an open incident, or an incident store not in force."""
    try:
        blocked = open_incidents(conn, lane=lane)
    except (schema.IncidentsUnmigrated, schema.SchemaRefused, StoreUnreadable,
            sqlite3.Error) as exc:
        raise incidents.LaneBlocked(lane, [], reason=str(exc)) from None
    if blocked:
        raise incidents.LaneBlocked(lane, [row["id"] for row in blocked])


def require_custody(conn, lane=None, target=None):
    """Refuse a custody placement for a blocked lane or a tainted artifact."""
    if lane is not None:
        try:
            require_lane(conn, lane)
        except incidents.LaneBlocked as exc:
            raise incidents.CustodyRefused(
                lane, target,
                exc.reason or f"lane blocked by {list(exc.incident_ids)}") from None
    if target is not None:
        wanted = os.path.normcase(os.path.abspath(str(target)))
        try:
            rows = open_incidents(conn)
        except (schema.IncidentsUnmigrated, schema.SchemaRefused,
                StoreUnreadable, sqlite3.Error) as exc:
            raise incidents.CustodyRefused(lane, target, str(exc)) from None
        for row in rows:
            held = row.get("target")
            if held and os.path.normcase(os.path.abspath(str(held))) == wanted:
                raise incidents.CustodyRefused(
                    lane, target,
                    f"the artifact is under open incident {row['id']}")
