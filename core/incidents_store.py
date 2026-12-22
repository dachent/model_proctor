#!/usr/bin/env python3
"""incidents_store — the incident store in `control.db`, fail-closed (STO-4).

S1b's `incidents.json` may be missing, and before this file that read as "no
incidents". Once `control.db` exists the incident source is a recorded fact, and
the difference matters: deleting a JSON file would otherwise release every
blocked lane. So:

  * a new store records `incidents_source = unmigrated`, and every read refuses
    with `IncidentsUnmigrated` until P11 has imported the file;
  * a migrated store with no open rows is "no incidents" — the legitimate empty
    answer;
  * a store that cannot be read keeps the lane blocked (S1b's `StoreUnreadable`
    rule, now on the database);
  * the import happens once; a second one is refused, and the record carries
    what was imported and skipped.

The exceptions are S1b's own (`incidents.LaneBlocked`, `CustodyRefused`) so a
caller that switches from the JSON store changes one import and nothing else.

P11 imports `incidents.json` and routes `incidents.py`'s call sites here; the
gate below is what it must keep. Until then this is PARTIAL: the store is
faithful, the migration has not run.

Stdlib only, Python 3.10.
"""
import os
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


def open_store(path, create=False):
    """Open the control store for incident reads; refuse anything unreadable."""
    return schema.open_control(path, create=create)


def source(conn):
    """The recorded incident source; an unknown value refuses."""
    return schema.incidents_source(conn)


def _require_tables(conn):
    schema.require_tables(conn, schema.REQUIRED_TABLES["sto-4"])


def mark_imported(conn, imported, path, skipped=0, sha256=None, at=None):
    """Record that the JSON store has been imported; idempotent only by refusal."""
    _require_tables(conn)
    current = schema.incidents_source(conn)
    if current == "control.db":
        raise ImportAlreadyDone(path)
    schema.set_incidents_source(conn, "control.db")
    conn.execute(
        "INSERT INTO incident_imports(id, at, source, path, sha256, imported, "
        "skipped, note) VALUES(?, ?, 'json', ?, ?, ?, ?, NULL)",
        ("IMP-" + uuid.uuid4().hex[:12],
         at or time.strftime("%Y-%m-%dT%H:%M:%S"), str(path), sha256,
         int(imported), int(skipped)))
    return source(conn)


def open_incidents(conn, lane=None):
    """Every open incident, or a refusal when the store is not in force."""
    _require_tables(conn)
    schema.require_incidents_source(conn)
    rows = conn.execute(
        "SELECT id, lane, session, target, rules, status, opened_at "
        "FROM incidents WHERE status='open' ORDER BY opened_at, id").fetchall()
    found = [dict(row) for row in rows]
    if lane is not None:
        found = [row for row in found if row["lane"] == str(lane)]
    return found


def lane_blocked(conn, lane):
    """True when the lane is blocked — an unmigrated or unreadable store blocks too."""
    try:
        return bool(open_incidents(conn, lane=lane))
    except (schema.IncidentsUnmigrated, schema.SchemaRefused):
        return True


def lane_blocked_path(path, lane):
    """The same question against a store path; a store that will not open blocks."""
    try:
        conn = open_store(path)
    except schema.SchemaRefused:
        return True
    try:
        return lane_blocked(conn, lane)
    finally:
        conn.close()


def require_lane(conn, lane):
    """Refuse a lane with an open incident, or an incident store not in force."""
    try:
        blocked = open_incidents(conn, lane=lane)
    except (schema.IncidentsUnmigrated, schema.SchemaRefused) as exc:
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
        except (schema.IncidentsUnmigrated, schema.SchemaRefused) as exc:
            raise incidents.CustodyRefused(lane, target, str(exc)) from None
        for row in rows:
            held = row.get("target")
            if held and os.path.normcase(os.path.abspath(str(held))) == wanted:
                raise incidents.CustodyRefused(
                    lane, target,
                    f"the artifact is under open incident {row['id']}")
