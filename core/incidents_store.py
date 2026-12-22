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


def _read_source(path):
    """S1b's JSON store at `path`, or None when the path is not one."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("incidents"), list):
        return None
    return data["incidents"]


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

    `imported` is the number claimed. When `rows` is given they are inserted
    first; either way the number of incident rows present must equal the claim,
    or the whole thing rolls back and the source stays `unmigrated`.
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
    if source_rows is not None:
        open_in_source = [row for row in source_rows
                          if (row.get("status") or "open") == "open"]
        named = {row.get("id") for row in (rows or ())
                 if (row.get("status") or "open") == "open"}
        missing = [row["id"] for row in open_in_source if row["id"] not in named]
        if missing:
            raise ImportRefused(
                "import_skips_open_incident",
                f"{len(missing)} open incident(s) would be skipped "
                f"({missing[:3]}); an open incident must be imported")
    merged = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows or ():
            try:
                _insert_incident(conn, row)
            except sqlite3.IntegrityError as exc:
                if "incidents.lane, incidents.target" in str(exc):
                    merged += 1
                    continue
                raise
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
