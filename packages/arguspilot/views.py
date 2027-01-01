#!/usr/bin/env python3
"""views — status, ETA and the tracker view, from what the stores say.

OPS-1: every figure is rendered from `control.db` (or the file that really holds
it), read where it is, with the time it was read. Five states, told apart:

| state | means |
|---|---|
| `OK` | the figure was read, and is inside its staleness bound |
| `STALE` | read, older than its bound |
| `UNREADABLE` | the source is there and cannot be read (or is missing) |
| `NOT_RECORDED` | no step writes this figure yet; the seam names the owner step |
| `UNKNOWN` | a wrong shape that is neither absence nor a reading |

`NOT_RECORDED` is a different word from `UNREADABLE` on purpose: a figure nobody
records is not a broken store. The status reads the tick events, the store's own
tables (`tickets`, `owner_holds`, incidents, `remote_write_intents`, `usage`,
`backups`, `receipts`), the spool folder and the WAL file. The ETA comes from
finished runs (`runs.started_at` -> `runs.ended_at`), never a caller's file.
`evidence()` bundles the ledger's own evidence rows: receipts, verdicts and asks
by id and hash.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/views.py status --state <state-root> [--db X]
  python packages/arguspilot/views.py eta --state <state-root> --remaining N
  python packages/arguspilot/views.py tracker --ledger <rows.json> --tracker <rows.json>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import state_service  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "Views"
CONTROLS = ("ctl-s9-tracker-unreadable",)
SCHEMA = "bvh.views/1"
#: A tracker state that is closed: a title may be reused, as the board reads it.
CLOSED_STATES = ("DONE", "CLOSED", "CANCELLED", "CANCELED", "REJECTED")
OK, STALE, UNREADABLE, NOT_RECORDED, UNKNOWN = (
    "OK", "STALE", "UNREADABLE", "NOT_RECORDED", "UNKNOWN")
#: name, label, staleness bound (None: a count), the step that records it, and
#: the module that owes it when nothing records it yet.
SOURCES = (
    ("last_tick", "last completed tick", 60, "S7a", "gov/tick.py"),
    ("tickets", "tickets in the ledger", None, "S2", "core/ledger.py"),
    ("open_holds", "holds still held", None, "S2", "core/grant_register.py"),
    ("open_incidents", "open incidents", None, "S1b", "core/incidents_store.py"),
    ("outcome_unknown", "open OUTCOME_UNKNOWN rows", None, "S2",
     "core/remote_writes.py"),
    ("leases_held", "leases held", None, "S2", "core/lease_store.py"),
    ("backup", "last backup", 90000, "S2", "core/backup.py"),
    ("spool_oldest", "oldest spool request", 300, "S2",
     "core/state_service.py"),
    ("wal_bytes", "WAL bytes", None, "S2", "gov/wal.py"),
    ("usage", "last usage reported", 3600, "S2", "core/usage_log.py"),
    ("tracker_read", "last tracker read", 120, "S5", "gov/upkeep.py"),
    ("restriction_read", "last restriction read", 900, "S5", "gov/upkeep.py"),
    ("governor_restarts", "governor restarts", None, "S7b", "gov/upkeep.py"),
    ("code_host_requests", "code-host requests (last hour)", 3600, "S5",
     "core/remote_writes.py"),
    ("code_host_429", "code-host 429 replies (last hour)", 3600, "S5",
     "gov/upkeep.py"),
    ("anchor", "the chain anchor", None, "WIRE-E", "gov/upkeep.py"),
    ("owner_account", "the owner's accounts", None, "OPS-B",
     "gov/owner_channel.py"),
)
#: A governor whose configuration leaves a check switched off is not clean: the
#: anchor (LED-1) posts nothing, and that is a state of the governor, not a
#: missing figure.
NOT_CONFIGURED = "NOT_CONFIGURED"
#: The states that are neither green nor red (s2-lessons1 point 5).
NOT_A_VERDICT = ("NOT_RECORDED", "UNKNOWN")
TIME_SHAPES = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
               "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z")


class ViewRefused(RuntimeError):
    """One typed refusal; `code` names the rule that refused."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _time(text):
    if not isinstance(text, str) or not text.strip():
        return None
    for shape in TIME_SHAPES:
        try:
            value = datetime.strptime(text.strip(), shape)
        except ValueError:
            continue
        return value if value.tzinfo else value.astimezone()
    return None


def _now(value=None):
    if value is None:
        return datetime.now().astimezone()
    if isinstance(value, datetime):
        return value if value.tzinfo else value.astimezone()
    parsed = _time(value)
    if parsed is None:
        raise ViewRefused("status", "view_shape", "now is not a time")
    return parsed


def _row(name, label, state, *, value=None, at=None, why=None, step=None,
         module=None):
    return {"name": name, "label": label, "state": state, "value": value,
            "at": at, "why": why, "step": step, "module": module}


def _aged(row, bound, now):
    if row["at"] is None:
        return row
    stamp = _time(row["at"])
    if stamp is None:
        row.update(state=UNREADABLE, why="timestamp is half-written", value=None)
        return row
    age = (now - stamp).total_seconds()
    if age < 0:
        row.update(state=UNREADABLE, why="future-dated", value=None)
        return row
    row["age"] = age
    if bound is not None and age > bound:
        row["state"] = STALE
        row["why"] = "older than %ds" % bound
    return row


def _open(db):
    if not Path(db).is_file():
        raise ViewRefused("status", "store_unreadable",
                          "%s: the store is not there" % (db,))
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        raise ViewRefused("status", "store_unreadable",
                          "%s: %s" % (db, exc)) from None


def _one(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()


def _wal_module():
    """The governor's `wal` module, wherever this tree puts it (M3's caller)."""
    try:
        import wal as module
        return module
    except ImportError:
        import importlib.util
        path = Path(__file__).resolve().parent / "gov" / "wal.py"
        spec = importlib.util.spec_from_file_location("_arguspilot_wal", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


def _status_body(conn, now):
    """The store's rows, read inside one bounded transaction (`wal.reader`)."""
    rows = []
    tick = _one(conn, "SELECT at, entity_id, payload FROM events "
                      "WHERE entity_type='tick' ORDER BY seq DESC LIMIT 1")
    if tick is None:
        rows.append(_row("last_tick", "last completed tick", NOT_RECORDED,
                         why="no tick event yet", step="S7a"))
    else:
        at = tick["at"]
        body = {}
        try:
            body = json.loads(tick["payload"] or "{}")
        except ValueError:
            body = {}
        rows.append(_aged(_row("last_tick", "last completed tick", OK,
                               value=body.get("release_revision"), at=at),
                          60, now))
    tickets = _one(conn, "SELECT COUNT(DISTINCT entity_id) AS n FROM events "
                         "WHERE entity_type='ticket'")["n"]
    rows.append(_row("tickets", "tickets in the ledger", OK, value=tickets))
    holds = _one(conn, "SELECT COUNT(*) AS n FROM owner_holds "
                       "WHERE state IN ('held','active','pending')")["n"]
    rows.append(_row("open_holds", "holds still held", OK, value=holds))
    unknown = _one(conn, "SELECT COUNT(*) AS n FROM remote_write_intents "
                         "WHERE state='OUTCOME_UNKNOWN'")["n"]
    rows.append(_row("outcome_unknown", "open OUTCOME_UNKNOWN rows", OK,
                     value=unknown))
    held = _one(conn, "SELECT COUNT(*) AS n FROM leases "
                      "WHERE state='held'")["n"]
    rows.append(_row("leases_held", "leases held", OK, value=held))
    incidents = _one(conn, "SELECT COUNT(*) AS n FROM incidents "
                           "WHERE status='open'")["n"]
    rows.append(_row("open_incidents", "open incidents", OK, value=incidents))
    backup = _one(conn, "SELECT MAX(at) AS at, COUNT(*) AS n FROM backups")
    if backup["n"] == 0:
        rows.append(_row("backup", "last backup", NOT_RECORDED,
                         why="no backup row", step="S2"))
    else:
        rows.append(_aged(_row("backup", "last backup", OK,
                               value=backup["n"], at=backup["at"]),
                          90000, now))
    usage = _one(conn, "SELECT reported_at, usage_state FROM usage "
                       "WHERE usage_state='reported' "
                       "ORDER BY reported_at DESC LIMIT 1")
    if usage is None:
        rows.append(_row("usage", "last usage reported", NOT_RECORDED,
                         why="no reported usage row", step="S2"))
    else:
        rows.append(_aged(_row("usage", "last usage reported", OK,
                               value="reported", at=usage["reported_at"]),
                          3600, now))
    # OPS-1's two counts are readings when the store says they were read:
    # the governor records every process it starts (`governor_start` /
    # `governor_restart`) and one rate-limit read per tick
    # (`code_host_429_read`). A zero is then a reading with its own time; a
    # store where nothing recorded the count reads NOT_RECORDED, never a
    # zero nobody wrote ("nobody recorded it" and "fresh" are two words).
    process = _one(conn, "SELECT COUNT(*) AS n, MAX(at) AS at FROM events "
                         "WHERE entity_type IN ('governor_start', "
                         "'governor_restart')")
    if not process["n"]:
        rows.append(_row("governor_restarts", "governor restarts",
                         NOT_RECORDED, step="S7b",
                         why="no tick has stated the governor's restarts "
                             "yet"))
    else:
        restarts = _one(conn, "SELECT COUNT(*) AS n FROM events "
                              "WHERE entity_type='governor_restart'")["n"]
        rows.append(_row("governor_restarts", "governor restarts", OK,
                         value=restarts, at=process["at"]))
    requests = _one(conn, "SELECT COUNT(*) AS n FROM remote_write_intents "
                          "WHERE created_at >= strftime('%Y-%m-%dT%H:%M:%S', "
                          "'now','-1 hour')")
    rows.append(_row("code_host_requests", "code-host requests (last hour)",
                     OK, value=requests["n"]))
    # a `code_host_429` row is one reading of a reply; `code_host_429_read`
    # is the tick that met none and said so
    read = _one(conn, "SELECT COUNT(*) AS n, MAX(at) AS at FROM events "
                      "WHERE entity_type IN ('code_host_429', "
                      "'code_host_429_read')")
    if not read["n"]:
        rows.append(_row("code_host_429",
                         "code-host 429 replies (last hour)", NOT_RECORDED,
                         step="S5",
                         why="no tick has stated the code host's 429s yet"))
    else:
        replies = _one(conn, "SELECT COUNT(*) AS n FROM events "
                             "WHERE entity_type='code_host_429' AND at >= "
                             "strftime('%Y-%m-%dT%H:%M:%S','now','-1 hour')")
        rows.append(_row("code_host_429",
                         "code-host 429 replies (last hour)", OK,
                         value=replies["n"], at=read["at"]))
    return rows


def _status_rows(root, db, now, spool_root=None, published=None):
    """The status rows: one bounded read of the store, then the files beside it.

    M3: the store is read through `wal.reader`, one snapshot inside one
    transaction, which is interrupted at its bound. A reading that ran past the
    bound is a void reading, and a void reading is an unreadable status for
    every source, never half a status.

    S3-O20: a void is read **once more** in a fresh transaction — the rollback
    freed the log, so the second read holds it no longer than the bound — and a
    second void is the status: unreadable, naming the bound and the seconds it
    spent. `reread` is the first void's own text (or None): the second read must
    not hide the first. Twice in the package runs the first read of a fresh
    store was cut by the bound, and one stalled read should not become a status
    with no numbers in it.

    Returns `(rows, reread)`.

    `published` is the governor's own snapshot payload: the tracker and
    restriction reads are figures only the governor can observe, and it states
    them there (`tracker_read_at`, `restriction_read_at`).
    """
    rows = []
    published = published if isinstance(published, dict) else {}
    conn = _open(db)
    wal_module = _wal_module()
    void = None
    reread = None
    try:
        for _attempt in (1, 2):
            try:
                with wal_module.reader(
                        conn, "status",
                        wal_module.DEFAULT_READ_BOUND_SECONDS) as read:
                    rows = read(lambda open_conn: _status_body(open_conn, now))
                reread = None if void is None else str(void)
                break
            except wal_module.ReadingVoid as exc:
                if void is None:
                    void = exc                # one more read, fresh transaction
                    continue
                refused = ViewRefused("status", "store_unreadable", str(exc))
                refused.reread = str(void)
                raise refused from None
            except sqlite3.Error as exc:
                refused = ViewRefused("status", "store_unreadable", str(exc))
                refused.reread = None if void is None else str(void)
                raise refused from None
    finally:
        conn.close()
    for name, bound in (("tracker_read", 120), ("restriction_read", 900)):
        label = "last tracker read" if name == "tracker_read" \
            else "last restriction read"
        stamp = published.get(name + "_at")
        if not isinstance(stamp, str) or not stamp.strip():
            rows.append(_row(name, label, NOT_RECORDED,
                             why="the governor states no such read in its "
                                 "snapshot", step="S5",
                             module="core/readiness.py" if name == "tracker_read"
                             else "core/settings_preflight.py"))
        else:
            rows.append(_aged(_row(name, label, OK, value="read", at=stamp),
                              bound, now))
    spool = Path(spool_root) if spool_root else Path(root) / "spool"
    if spool.is_dir():
        stamps = []
        failed = 0
        for entry in spool.rglob("*.json"):
            try:
                stamps.append(entry.stat().st_mtime)
            except OSError:
                failed += 1
        if failed:
            rows.append(_row("spool_oldest", "oldest spool request",
                             UNREADABLE, why="%d file(s) cannot be read"
                             % failed))
        elif not stamps:
            rows.append(_row("spool_oldest", "oldest spool request", OK,
                             value="empty"))
        else:
            age = now.timestamp() - min(stamps)
            row = _row("spool_oldest", "oldest spool request",
                       STALE if age > 300 else OK, value=int(age))
            row["age"] = age
            rows.append(row)
    else:
        rows.append(_row("spool_oldest", "oldest spool request", UNREADABLE,
                         why="the spool folder is not there"))
    wal = Path(str(db) + "-wal")
    try:
        if wal.exists():
            rows.append(_row("wal_bytes", "WAL bytes", OK,
                             value=wal.stat().st_size))
        else:
            rows.append(_row("wal_bytes", "WAL bytes", OK, value=0,
                             why="no WAL file (nothing uncheckpointed)"))
    except OSError as exc:
        rows.append(_row("wal_bytes", "WAL bytes", UNREADABLE, why=str(exc)))
    try:
        # the row's reader owns its connection: the status read's is closed by
        # the time the rows after it are added
        anchor_conn = _open(db)
        try:
            anchor = _one(anchor_conn,
                          "SELECT payload FROM events WHERE "
                          "entity_type='anchor_state' ORDER BY seq DESC LIMIT 1")
        finally:
            anchor_conn.close()
    except sqlite3.Error as exc:
        rows.append(_row("anchor", "the chain anchor", UNREADABLE,
                         why=str(exc)))
    else:
        if anchor is None:
            rows.append(_row("anchor", "the chain anchor", NOT_RECORDED,
                             why="no tick has stated the anchor's setting yet",
                             step="WIRE-E"))
        else:
            import json
            try:
                body = json.loads(anchor[0] or "{}")
            except ValueError:
                body = {}
            if body.get("state") == "configured":
                rows.append(_row("anchor", "the chain anchor", OK,
                                 value=body.get("anchor_issue")))
            else:
                rows.append(_row("anchor", "the chain anchor", NOT_CONFIGURED,
                                 why=body.get("why") or "the anchor is off",
                                 step="WIRE-E"))
    try:
        # the owner's platform accounts (AUT-2): written when they change, by
        # the owner channel's own stage; the doctor names a missing one.
        figure_conn = _open(db)
        try:
            figure = _one(figure_conn,
                          "SELECT payload FROM events WHERE "
                          "entity_type='owner_account' ORDER BY seq DESC "
                          "LIMIT 1")
        finally:
            figure_conn.close()
    except sqlite3.Error as exc:
        rows.append(_row("owner_account", "the owner's accounts", UNREADABLE,
                         why=str(exc)))
    else:
        # LED-4#0 (r24): under one login the drift cannot attribute a keyless
        # object, and the governor's own reconcile says so once. The status
        # names that state rather than a per-comment finding nobody can act on.
        shared = None
        shared_conn = _open(db)
        try:
            shared = _one(shared_conn,
                          "SELECT count(*) AS n FROM events, json_each("
                          "events.payload, '$.answer.found') WHERE "
                          "events.entity_type='spool_request' AND events.seq = ("
                          "SELECT max(seq) FROM events WHERE "
                          "entity_type='spool_request' AND json_extract(payload, "
                          "'$.verb')='reconcile') AND json_extract("
                          "json_each.value, '$.why')='comment:owner-account'")
        except sqlite3.Error as exc:
            rows.append(_row("owner_account", "the owner's accounts",
                             UNREADABLE, why=str(exc)))
            shared = None
        finally:
            shared_conn.close()
        if shared is not None and shared["n"]:
            # r27: a row of its own. `owner_account` keeps its own verdict —
            # unconfigured, unreadable or dead is still red; only this state,
            # which is stated and cannot be checked under one login, is exempt.
            rows.append(_row("owner_shared", "the owner's account with the "
                             "harness", UNKNOWN,
                             why="not checked: the harness writes with the "
                                 "owner's account, so a keyless object cannot "
                                 "be told ours from the owner's",
                             step="OPS-B", module="gov/owner_channel.py"))
        if figure is None:
            # the channel's own first word: a store where nothing about the
            # owners is written yet is `fresh`, and it is clean in the doctor
            # (OPS-B); NOT_RECORDED is for a figure nobody can record
            rows.append(_row("owner_account", "the owner's accounts", OK,
                             value="fresh",
                             why="nothing is written yet: no owner item has "
                                 "been paged and no channel compared"))
        else:
            import json as _json
            try:
                body = _json.loads(figure[0] or "{}")
            except ValueError:
                body = {}
            if body.get("state") == "configured":
                rows.append(_row("owner_account", "the owner's accounts", OK,
                                 value=body.get("tracker_owner")
                                 or body.get("code_owner")))
            elif body.get("state") == "fresh":
                # OPS-B: nothing is written yet is no fault, and it says so
                rows.append(_row("owner_account", "the owner's accounts", OK,
                                 value="nothing is written yet",
                                 why=body.get("why")))
            else:
                rows.append(_row("owner_account", "the owner's accounts",
                                 NOT_CONFIGURED,
                                 why=body.get("why") or "no owner is named"))
    missing = {"tracker_read": "S5", "restriction_read": "S5"}
    present = {row["name"] for row in rows}
    for name, label, bound, step, module in SOURCES:
        if name in present:
            continue
        rows.append(_row(name, label, NOT_RECORDED,
                         why="no step records it yet", step=step,
                         module=module))
    order = [one[0] for one in SOURCES]
    # a row of its own that no source table names (the shared login, r27) sorts
    # after the table's own rows; it carries its own step and module
    rows.sort(key=lambda one: order.index(one["name"])
              if one["name"] in order else len(order))
    index = {one[0]: one for one in SOURCES}
    read_at = now.strftime("%Y-%m-%dT%H:%M:%S")
    for row in rows:
        row["read_at"] = read_at
        source = index.get(row["name"])
        if source is not None:
            row["step"] = row.get("step") or source[3]
            row["module"] = row.get("module") or source[4]
    return rows, reread


def _bounded(db, what, call):
    """`call(conn)` inside one `wal.reader` read of `db` (OPS/M3, same bound).

    `lanes`, `_runs` and `evidence` are shipped reads of `control.db` like the
    status figures: a raw connection would hold a read transaction with no
    bound, so each goes through the reader and a cut is named as in status
    (`store_unreadable`, the void's own text with its bound and seconds).
    """
    wal_module = _wal_module()
    conn = _open(db)
    try:
        try:
            with wal_module.reader(conn, what,
                                   wal_module.DEFAULT_READ_BOUND_SECONDS) as read:
                return read(call)
        except (wal_module.ReadingVoid, sqlite3.Error) as exc:
            raise ViewRefused(what, "store_unreadable", str(exc)) from None
    finally:
        conn.close()


def lanes(db, now):
    """One entry per bound session: its lane, its session, the last turn's age.

    4.10's per-lane reading, from the ledger alone: `sessions` names the lane the
    governor bound, and `gov/turns.py` writes one `turn_check` event per turn with
    the session id and the time it was checked. A lane with no turn yet carries
    `at: null, age: null` — the honest absence, never a guess at activity.
    """
    def read(conn):
        rows = [dict(one) for one in conn.execute(
            "SELECT sid, lane, state FROM sessions WHERE lane IS NOT NULL "
            "AND lane != '' ORDER BY lane, sid")]
        stamps = {}
        for one in conn.execute(
                "SELECT entity_id, MAX(at) AS at FROM events WHERE "
                "entity_type='turn_check' GROUP BY entity_id"):
            stamps[str(one["entity_id"])] = one["at"]
        return rows, stamps

    rows, stamps = _bounded(db, "status", read)
    out = []
    for row in rows:
        at = stamps.get(str(row["sid"]))
        age = None
        if at is not None:
            stamp = _time(at)
            if stamp is not None:
                age = max(0.0, (now - stamp).total_seconds())
        out.append({"lane": row["lane"], "sid": row["sid"],
                    "state": row["state"], "last_turn_at": at,
                    "age": age})
    return out


def status(state_root, now=None, db_path=None, spool_root=None):
    """Every figure from the store or the file that holds it."""
    reference = _now(now)
    root = Path(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    snapshot = state_service.read_snapshot(
        root, now=reference.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S"))
    reread = None
    try:
        rows, reread = _status_rows(root, db, reference, spool_root=spool_root,
                                    published=snapshot.payload)
        rows.extend(probe_rows(root))
        by_lane = lanes(db, reference)
        snap = {"stale": bool(snapshot.stale), "reason": snapshot.reason,
                "tick": snapshot.tick, "tick_at": snapshot.tick_at}
    except ViewRefused as exc:
        # a cut first read is stated even when a later part is the one refused
        # (neon finding 10b): the exception's own reread wins, then the local one
        carried = getattr(exc, "reread", None)
        return {"schema": SCHEMA, "snapshot": {"stale": True,
                                               "reason": exc.code},
                "rows": [_row(name, label, UNREADABLE, why=exc.detail,
                              step=step, module=module)
                         for name, label, _b, step, module in SOURCES],
                "reread": carried if carried is not None else reread,
                "read_at": reference.strftime("%Y-%m-%dT%H:%M:%S")}
    return {"schema": SCHEMA, "snapshot": snap, "rows": rows,
            "lanes": by_lane, "reread": reread,
            "read_at": reference.strftime("%Y-%m-%dT%H:%M:%S")}


def probe_rows(state_root, path=None):
    """AT-ISO's channels as `probes` recorded them, each with its statements.

    A record that is not there is `NOT_RECORDED` for every channel, naming
    `gov/probes.py` — the module that writes it. A record that cannot be read is
    one `UNREADABLE` row: a probe nobody can read is not a green channel.
    """
    target = Path(path) if path else Path(state_root) / "probes.json"
    # L-7: the eight reachable transports are channels of the same record; a
    # record nobody wrote is NOT_RECORDED for them too, not silent.
    channels = ("state", "custody", "gov", "governor_stop",
                "python-c", "claude", "kimi", "global-claude-md",
                "global-agents-md", "tools", "pip-user-site", "npm-prefix",
                "push", "tracker_transition", "spool_write", "mutating_verb",
                "session_prompt")
    if not target.is_file():
        return [_row(name, "channel %s (3.1)" % (name,), NOT_RECORDED,
                     why="no probe record; run `probes`", step="S7a",
                     module="gov/probes.py") for name in channels]
    try:
        body = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [_row("probes", "the probe record", UNREADABLE,
                     why="%s cannot be read" % (target,), step="S7a",
                     module="gov/probes.py")]
    rows = []
    for one in body.get("channels") or ():
        if not isinstance(one, dict) or not one.get("channel"):
            continue
        statements = one.get("statements") or {}
        outcome = one.get("outcome")
        state = OK if outcome in ("refused", "possible") else (
            UNKNOWN if outcome == "unknown" else UNREADABLE)
        rows.append(_row(one["channel"], "channel %s: %s"
                         % (one["channel"], outcome), state,
                         value=outcome, at=one.get("at"),
                         why=(one.get("detail") or None), step="S7a",
                         module="gov/probes.py"))
        rows[-1]["statements"] = {name: statements.get(name)
                                  for name in ("refused", "deviation_observable",
                                               "attributable")}
        rows[-1]["enforced"] = bool(one.get("enforced"))
    for row in rows:
        row["read_at"] = body.get("at")
    return rows


def render_status(answer):
    if not isinstance(answer, dict) or not isinstance(answer.get("rows"), list):
        raise ViewRefused("render", "view_shape", "not a status answer")
    lines = []
    snap = answer.get("snapshot") or {}
    if snap.get("stale"):
        lines.append("SNAPSHOT: STALE (%s)" % (snap.get("reason") or "stale"))
    else:
        lines.append("SNAPSHOT: OK tick %s at %s"
                     % (snap.get("tick"), snap.get("tick_at")))
    if answer.get("reread"):
        lines.append("REREAD: the first read of the store was cut; the figures "
                     "below are the second read (%s)" % answer["reread"])
    for row in answer["rows"]:
        when = row.get("at") or "(no stamp)"
        read = row.get("read_at") or answer.get("read_at") or "unread"
        if row["state"] == OK:
            age = row.get("age")
            lines.append("%s: %s (at %s%s; read %s)"
                         % (row["label"], row.get("value"), when,
                            "; age %ds" % int(age) if age is not None else "",
                            read))
        elif row["state"] == STALE:
            lines.append("%s: STALE %s (at %s; %s; read %s)"
                         % (row["label"], row.get("value"), when,
                            row.get("why"), read))
        elif row["state"] == NOT_RECORDED:
            lines.append("%s: NOT_RECORDED (no step records it yet; owed by "
                         "%s, plan step %s; read %s)"
                         % (row["label"], row.get("module"),
                            row.get("step"), read))
        else:
            lines.append("%s: %s (at %s; %s; read %s)"
                         % (row["label"], row["state"], when,
                            row.get("why") or "unreadable", read))
    return "\n".join(lines) + "\n"


def _runs(db):
    rows = _bounded(db, "eta", lambda conn: conn.execute(
        "SELECT started_at, ended_at FROM runs "
        "WHERE started_at IS NOT NULL AND ended_at IS NOT NULL").fetchall())
    good, named = [], []
    for index, row in enumerate(rows, 1):
        start, end = _time(row["started_at"]), _time(row["ended_at"])
        if start is None or end is None or end < start:
            named.append({"index": index, "why": "half-written run times"})
            continue
        good.append((end - start).total_seconds())
    return good, named


def eta(state_root, remaining, now=None, db_path=None):
    """The ETA from the ledger's finished runs; no runs, no number."""
    if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
        raise ViewRefused("eta", "view_shape",
                          "remaining is a whole number of steps")
    db = Path(db_path) if db_path else state_service.store_path(state_root)
    good, named = _runs(db)
    if not good:
        return {"schema": SCHEMA, "shown": False,
                "reason": "no measured cycle-time basis", "named": named,
                "remaining": remaining}
    reference = _now(now)
    basis = {"n": len(good), "median_seconds": statistics.median(good),
             "min_seconds": min(good), "max_seconds": max(good)}
    seconds = basis["median_seconds"] * remaining
    finish = reference.timestamp() + seconds
    return {"schema": SCHEMA, "shown": True, "basis": basis,
            "remaining": remaining, "estimate_seconds": seconds,
            "eta": datetime.fromtimestamp(finish).astimezone().isoformat(),
            "named": named, "error": None}


def eta_error(answer, actual_seconds):
    if not answer.get("shown"):
        return {"measured": False, "why": "no ETA was shown"}
    if isinstance(actual_seconds, bool) or not isinstance(
            actual_seconds, (int, float)) or actual_seconds < 0:
        return {"measured": False, "why": "the actual finish is unreadable"}
    error = answer["estimate_seconds"] - float(actual_seconds)
    percent = (error / float(actual_seconds) * 100) if actual_seconds else None
    return {"measured": True, "error_seconds": error, "error_percent": percent,
            "basis": answer["basis"]}


def _short(value):
    return ("%.1f" % value).rstrip("0").rstrip(".")


def render_eta(answer, actual_seconds=None):
    if not isinstance(answer, dict):
        raise ViewRefused("render", "view_shape", "not an ETA answer")
    if not answer.get("shown"):
        return "ETA: not shown (%s)\n" % (answer.get("reason") or "no basis")
    basis = answer["basis"]
    text = ("ETA: %s (%d remaining; basis %d finished run(s), median %ss, "
            "range %ss-%ss)"
            % (answer["eta"], answer["remaining"], basis["n"],
               _short(basis["median_seconds"]), _short(basis["min_seconds"]),
               _short(basis["max_seconds"])))
    if actual_seconds is None:
        text += "; error not measured (the actual finish is not read yet)"
    else:
        error = eta_error(answer, actual_seconds)
        text += ("; error %ss against the actual finish"
                 % _short(error["error_seconds"])) if error["measured"] else \
                "; error not measured (%s)" % error["why"]
    return text + "\n"


def tracker_view(ledger_rows, tracker_rows):
    if not isinstance(ledger_rows, list) or not isinstance(tracker_rows, list):
        raise ViewRefused("tracker", "view_shape",
                          "ledger and tracker rows are lists")
    ledger, tracker = {}, {}
    for rows, out, what in ((ledger_rows, ledger, "ledger"),
                            (tracker_rows, tracker, "tracker")):
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("ticket"), str):
                raise ViewRefused("tracker", "view_shape",
                                  "a %s row is {ticket, state}" % (what,))
            out[row["ticket"]] = row.get("state")
    entries = []
    for ticket in sorted(set(ledger) | set(tracker)):
        board, seen = ledger.get(ticket), tracker.get(ticket)
        if board is None:
            state, divergent = "no ledger row", True
        elif seen is None:
            state, divergent = seen, True
        elif not isinstance(seen, str) or not seen:
            state, divergent = "unreadable", True
        elif seen != board:
            state, divergent = seen, True
        else:
            state, divergent = seen, False
        entries.append({"ticket": ticket, "ledger": board, "tracker": state,
                        "divergent": divergent})
    return {"schema": SCHEMA, "entries": entries,
            "divergent": [one["ticket"] for one in entries if one["divergent"]]}


TITLE_SPACE = re.compile(r"\s+")


def normalise_title(title):
    """One title's whole form: casefolded, runs of whitespace collapsed, trimmed.

    Nothing else is touched: a word dropped or a synonym guessed would make two
    different titles equal, and this check refuses, it never guesses.
    """
    if not isinstance(title, str) or not title.strip():
        raise ViewRefused("propose", "title_missing", "a new ticket needs a title")
    return TITLE_SPACE.sub(" ", title.casefold()).strip()


def propose(title, tracker_rows, *, ledger_rows=None):
    """Refuse a new ticket whose normalised title equals an open ticket's.

    The board is the tracker view's own reading: an open ticket is one whose
    tracker state is not a closed state. The refusal names the ticket it found.
    """
    wanted = normalise_title(title)
    if not isinstance(tracker_rows, list) or any(
            not isinstance(one, dict) or not isinstance(one.get("ticket"), str)
            or not isinstance(one.get("title"), str)
            for one in tracker_rows):
        raise ViewRefused("propose", "view_shape",
                          "a tracker row is {ticket, title, state}")
    for one in tracker_rows:
        if str(one.get("state") or "").upper() in CLOSED_STATES:
            continue
        if normalise_title(one["title"]) == wanted:
            raise ViewRefused("propose", "duplicate_title",
                              "open ticket %s already carries this title"
                              % one["ticket"])
    return {"schema": SCHEMA, "proposed": wanted, "duplicate": None}


def render_tracker(answer):
    if not isinstance(answer, dict) or not isinstance(answer.get("entries"), list):
        raise ViewRefused("render", "view_shape", "not a tracker answer")
    lines = ["TRACKER VIEW (the board shows the ledger state)"]
    for one in answer["entries"]:
        lines.append("%s: ledger=%s tracker=%s%s"
                     % (one["ticket"], one["ledger"], one["tracker"],
                        " DIVERGENT" if one["divergent"] else ""))
    return "\n".join(lines) + "\n"


def evidence(state_root, db_path=None):
    """The ledger's own evidence rows, by id and hash."""
    db = Path(db_path) if db_path else state_service.store_path(state_root)

    def read(conn):
        receipts = [dict(one) for one in conn.execute(
            "SELECT id, ticket_key, acceptance_item, artifact_hash, "
            "evidence_hash, terminal_status, issued_at FROM receipts "
            "ORDER BY issued_at, id")]
        verdicts = []
        for row in conn.execute("SELECT id, at, payload FROM events "
                                "WHERE entity_type='verdict' ORDER BY seq"):
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                body = {"unreadable": True}
            verdicts.append({"id": row["id"], "at": row["at"],
                             "hash": body.get("artifact_hash")
                             or body.get("hash")})
        asks = []
        for row in conn.execute("SELECT id, entity_id, at, payload FROM events "
                                "WHERE entity_type='ask' ORDER BY seq"):
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                body = {"unreadable": True}
            asks.append({"id": row["id"], "subject": row["entity_id"],
                         "at": row["at"], "text_hash": body.get("text_hash")})
        return receipts, verdicts, asks

    receipts, verdicts, asks = _bounded(db, "evidence", read)
    return {"schema": SCHEMA, "verb": "evidence", "receipts": receipts,
            "verdicts": verdicts, "asks": asks}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="views")
    sub = parser.add_subparsers(dest="verb", required=True)
    status_parser = sub.add_parser("status")
    status_parser.add_argument("--state", required=True)
    status_parser.add_argument("--db")
    status_parser.add_argument("--now")
    propose_parser = sub.add_parser("propose")
    propose_parser.add_argument("--tracker", required=True)
    propose_parser.add_argument("--title", required=True)
    tracker = sub.add_parser("tracker")
    tracker.add_argument("--ledger", required=True)
    tracker.add_argument("--tracker", required=True)
    eta_parser = sub.add_parser("eta")
    eta_parser.add_argument("--state", required=True)
    eta_parser.add_argument("--db")
    eta_parser.add_argument("--remaining", type=int, required=True)
    eta_parser.add_argument("--actual", type=float)
    args = parser.parse_args(argv)
    try:
        if args.verb == "status":
            print(render_status(status(args.state, args.now, args.db)), end="")
        elif args.verb == "propose":
            rows = json.loads(Path(args.tracker).read_text(encoding="utf-8"))
            try:
                answer = propose(args.title, rows)
            except ViewRefused as exc:
                print(json.dumps({"ok": False, "code": exc.code,
                                  "detail": exc.detail}), flush=True)
                return 1
            print(json.dumps(dict(answer, ok=True)), flush=True)
            return 0
        elif args.verb == "tracker":
            ledger = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
            rows = json.loads(Path(args.tracker).read_text(encoding="utf-8"))
            print(render_tracker(tracker_view(ledger, rows)), end="")
        else:
            answer = eta(args.state, args.remaining, db_path=args.db)
            print(render_eta(answer, args.actual), end="")
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "view_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)},
                         sort_keys=True))
        return 1
    except ifc.InterfaceRefused as exc:
        # the note in the S4 review: a broken release record is a named refusal,
        # never an unhandled traceback out of `store_path`
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1
    except ViewRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
