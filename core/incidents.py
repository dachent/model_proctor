#!/usr/bin/env python3
"""incidents — a secret hit opens an incident that only the owner can close
(STO-4, R11, R24).

The control: a credential-shaped string in a transcript, a wire log, an env dump
or any file headed for custody is an incident. While it is open

  * the lane whose output holds the hit is blocked — only that lane, not the
    session that started it and not its siblings (R24);
  * placing that artifact, or anything from that lane, in custody is refused;
  * closing it is an owner act with a record: an agent or governor close is
    refused, a close without a source id and a record is refused, and a second
    close is refused. Rotating the credential is the owner's, outside the
    harness (R11).

The record holds the rule, the path and the position — never the matched text,
so the store cannot become a second copy of the secret.

**One store is in force at any moment, and it is `state_dir/control.db`.** The
outbound gate, the state commands and the resume pack all read it, so a hit
recorded here is seen by every one of them. This module is the call site: the
gates and the two writers live in `incidents_store`, and `incidents.json` is
S1b's store, which is only ever a record for a store that has not been imported
yet. `store_path` is still that JSON file's path (the import derives its source
from it); `_control_path` is the store in force.

What each state of `control.db` means here:

  * **marker `control.db`** — every read and every write goes to the store, and
    an open row of the `incidents.json` beside it that the store does not hold is
    an **orphan**, which is an open incident (the store's own rule; see
    `incidents_store`). A repeat hit recorded while the store was away is found
    again by its `hit_id` after the store returns;
  * **marker `unmigrated`** — every gate refuses with the schema's own
    `incidents_unmigrated`, and a writer still records its hit in
    `incidents.json`: the hit must not be lost. It does so **while holding the
    store's write lock**, with the marker read inside that lock, so an import
    running at the same moment either carries the row or the row goes to
    `control.db` — never both, never neither. The JSON file's own lock is held
    for that write as well, so a writer that entered while there was no store
    cannot replace the file under it;
  * **no `control.db`** — the gates refuse too (a deleted store must not release
    a lane, `sto-4-missing-store-not-no-incidents`), and this module never
    creates one. A writer records in `incidents.json` and then looks again: if
    the store has appeared, it follows the marker for the same incident id.
    With no store lock to take, the JSON read-change-write runs under one
    exclusive **file lock** (`incidents.json.lock`, a byte-range lock the OS
    releases when the process dies), so two hits recorded at once cannot replace
    each other; a writer that cannot take it in `LOCK_SECONDS` is refused
    `lock_held` and writes nothing;
  * **unreadable, busy past the busy timeout, or of another schema** — the gates
    refuse, and a writer raises a typed refusal and writes nothing to the JSON.
    A raw `sqlite3` error never leaves this module.

An open and a close each write one `incident` ledger event in the same
transaction as their row, through the ledger's own `append`; the event names the
incident, its lane, its target and its rules (the source id for a close), never
the matched text and never the record's text. While the marker is `unmigrated`
or there is no store, the row is in the JSON file and there is no ledger in
force to carry the event: the import record is that row's provenance.

Stdlib only, Python 3.10.
"""
import json
import os
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

SCHEMA = "bvh.incidents/v1"
STORE_NAME = "incidents.json"
LOCK_SUFFIX = ".lock"
ROLE_OWNER = "owner"

# How long a writer waits for the JSON lock before it refuses. The JSON write is
# two file operations, so a writer that cannot take it in this long is told to
# retry (the store's own word: `lock_held`).
LOCK_SECONDS = 5.0


class LaneBlocked(PermissionError):
    """The lane's output holds an open incident (or the store is unreadable)."""

    def __init__(self, lane, incident_ids, reason=None):
        self.lane = lane
        self.incident_ids = tuple(incident_ids)
        self.reason = reason
        detail = reason or (f"open incident(s) {list(self.incident_ids)}; "
                            f"only the owner closes one")
        super().__init__(f"lane {lane!r} is blocked: {detail}")


class CustodyRefused(PermissionError):
    """A custody placement refused because of an open incident."""

    def __init__(self, lane, target, reason):
        self.lane = lane
        self.target = str(target) if target is not None else None
        self.reason = reason
        super().__init__(f"custody refused for lane {lane!r}, "
                         f"target {self.target!r}: {reason}")


class OwnerOnly(PermissionError):
    """Only the owner closes an incident."""


class RecordRequired(ValueError):
    """A close needs a record and its owner-channel source id."""


class RecordNotBound(ValueError):
    """The close record does not name the incident it would close."""


class ItemRefused(ValueError):
    """The lane, the target or the session is not text a store can hold."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail or ''}".strip())


# What the harness can say about the owner channel: the role is a string the
# caller supplies and every lane shares one login, so a close is `possible`,
# never `refused` (plan 3.1, and the AT-ISO record prints it that way).
OWNER_CHANNEL_ASSURANCE = "possible"


class ScanRefused(RuntimeError):
    """The artifact could not be scanned, so it cannot be placed."""

    def __init__(self, path, failures):
        self.path = str(path)
        self.failures = list(failures)
        super().__init__(f"scan refused for {self.path}: {self.failures}")


class StoreUnreadable(RuntimeError):
    """The incident store exists but cannot be read as one.

    Fail closed: a store that cannot be read is not "no incidents" — that
    would release every blocked lane on a corrupt file or a locked one. A
    *missing* store blocks too (`sto-4-missing-store-not-no-incidents`): once
    `control.db` is the store in force, deleting it would release every lane.
    """

    def __init__(self, path, reason):
        self.path = str(path)
        self.reason = reason
        super().__init__(f"store_unreadable: {self.path}: {reason}")


# ---------------------------------------------------------------------------
# The store this module asks; imported inside the functions, because
# `incidents_store` imports this module for its own exception types.
# ---------------------------------------------------------------------------

def _store():
    import incidents_store

    return incidents_store


def _schema():
    import state_schema

    return state_schema


def _control_path(state_dir):
    """The store in force, as `state_service.store_path` answers it.

    The record's store can be a file beside the default one after a schema
    change (LED-1 R24); a reader that names `control.db` itself reads the old
    store and, on an upgraded root, refuses `upgrade_required` -- AJ-2.
    """
    import state_service
    try:
        return state_service.store_path(state_dir)
    except Exception as exc:                    # noqa: BLE001 - fail closed
        code = getattr(exc, "code", None)
        if code is not None:
            raise StoreUnreadable(state_dir, "%s: %s" % (code, exc)) from None
        raise


def store_path(state_dir):
    """S1b's JSON file beside the store; never read or written once migrated.

    Kept public because the import derives its source from it
    (`incidents_migrate.store_path`) and because an unmigrated store still
    records a hit there.
    """
    return Path(state_dir) / STORE_NAME


# ---------------------------------------------------------------------------
# The JSON file's one writer at a time
# ---------------------------------------------------------------------------

def _lock_byte(fd):
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_byte(fd):
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _exclusive(state_dir):
    """One exclusive lock over the JSON file's read-change-write.

    Every write of `incidents.json` holds it — with no `control.db` there is no
    store lock to take, and two hits recorded at once would read the same file
    and replace it one over the other; with an `unmigrated` store the store's
    `BEGIN IMMEDIATE` orders a writer against the import, and this lock orders it
    against a writer that entered while there was no store at all. The two are
    never waited for in the opposite order: the no-store path lets this lock go
    before it looks for the store, so nothing holds this lock while waiting for
    the store's.

    The lock is a byte-range lock on `incidents.json.lock` — the same idiom
    `core/cap_meter.py::_exclusive` uses — so the OS releases it when the process
    dies and a killed writer never blocks for ever. The wait is bounded, and a
    writer that still cannot take it is refused `lock_held`: it writes nothing.
    """
    path = Path(state_dir) / (STORE_NAME + LOCK_SUFFIX)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _typed(exc, state_dir) from None
    store = _store()
    deadline = time.monotonic() + LOCK_SECONDS
    fd = None
    try:
        while fd is None:
            try:
                fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
            except OSError as exc:
                if fd is not None:
                    os.close(fd)
                    fd = None
                if time.monotonic() >= deadline:
                    raise store.busy(path, f"the JSON lock cannot be opened "
                                           f"({type(exc).__name__})") from None
                time.sleep(0.01)
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                _lock_byte(fd)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise store.busy(
                        path, f"another writer holds the JSON lock "
                              f"({type(exc).__name__}); nothing was written"
                    ) from None
                time.sleep(0.01)
        yield
    finally:
        if fd is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                _unlock_byte(fd)
            except OSError:
                pass
            os.close(fd)


def _now(at=None):
    if at is not None:
        return str(at)
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _new_id():
    return ("INC-" + time.strftime("%Y%m%dT%H%M%S") + "-"
            + uuid.uuid4().hex[:8])


def _detail(exc):
    """A refusal's own detail, for wrapping it in this module's class."""
    for name in ("detail", "reason"):
        value = getattr(exc, name, None)
        if value:
            return str(value)
    return str(exc)


_KEEP = ("IncidentsUnmigrated", "WriteRefused", "StoreUnreadable", "LaneBlocked",
         "CustodyRefused", "OwnerOnly", "RecordRequired", "RecordNotBound",
         "ItemRefused", "ScanRefused")
_KEEP_BUILTIN = (KeyError, ValueError, PermissionError)


def _typed(exc, path=None):
    """One store failure as a typed refusal; a raw sqlite3 error never leaves.

    Every refusal this module raises on purpose passes through unchanged; what
    this catches is the store's own `sqlite3.Error` (a read-only file, a closed
    connection, a busy one, a value it cannot bind) and a file system error, and
    it becomes `StoreUnreadable` with the reason kept. `KeyboardInterrupt` and
    `SystemExit` are not exceptions a store raised: they pass through.
    """
    if not isinstance(exc, Exception):
        return exc
    if isinstance(exc, _KEEP_BUILTIN):
        return exc
    for name in _KEEP:
        kind = globals().get(name)
        if isinstance(kind, type) and isinstance(exc, kind):
            return exc
    return StoreUnreadable(path or "<store>", _detail(exc))


def _text(value, what):
    """A lane, a target or a session as text, refusing a lone surrogate.

    A lone surrogate cannot be encoded as UTF-8, so no store — the `incidents`
    table or the JSON file — can hold it; the refusal comes before anything is
    written, whatever the marker says.
    """
    text = "" if value is None else str(value)
    if any(0xD800 <= ord(character) <= 0xDFFF for character in text):
        raise ItemRefused("incident_text_invalid",
                          f"the {what} holds a lone surrogate, which no store "
                          f"can hold")
    return text


def _connection(path, write=False):
    """A connection to the store in force, or the typed refusal it stands for."""
    store = _store()
    schema = _schema()
    try:
        conn = store.open_store(path)
    except (schema.SchemaRefused, store.StoreUnreadable, sqlite3.Error) as exc:
        raise store.failure(path, exc) from None
    if write:
        try:
            store.begin(conn, path)
        except BaseException:
            conn.close()
            raise
    return conn


def _row_dict(row):
    """One stored row in the shape this module's callers have always had."""
    store = _store()
    rules = store.rules_list(row.get("rules"))
    closed = None
    if row.get("status") == "closed":
        closed = {"at": row.get("closed_at"), "record": row.get("close_record"),
                  "source_id": row.get("close_source_id"),
                  "role": ROLE_OWNER,
                  "channel": row.get("close_channel") or OWNER_CHANNEL_ASSURANCE}
    return {"schema": SCHEMA, "id": row["id"], "opened_at": row["opened_at"],
            "lane": row["lane"], "session": row.get("session"),
            "target": row["target"], "rules": list(rules),
            "status": row["status"], "closed": closed}


# ---------------------------------------------------------------------------
# The JSON record: only while no store is in force
# ---------------------------------------------------------------------------

def _load(state_dir):
    path = store_path(state_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema": SCHEMA, "incidents": []}
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise StoreUnreadable(path, f"{type(exc).__name__}: {exc}") from None
    try:
        data = json.loads(raw)
    except RecursionError:
        raise StoreUnreadable(path, "nested too deeply to read") from None
    except ValueError as exc:
        raise StoreUnreadable(path, f"not JSON: {exc}") from None
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA
            or not isinstance(data.get("incidents"), list)):
        raise StoreUnreadable(path, "wrong shape: not a bvh.incidents/v1 store")
    for row in data["incidents"]:
        if not isinstance(row, dict) or not row.get("id"):
            raise StoreUnreadable(path, "a row is not an object with an id")
    return data


def _save(state_dir, data):
    """Write the JSON store in place, retrying a sharing error, or refuse typed."""
    store = _store()
    try:
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StoreUnreadable(state_dir, f"the state folder cannot be made: "
                                         f"{type(exc).__name__}: {exc}") from None
    target = store_path(state_dir)
    temporary = target.with_name(target.name + ".tmp")
    try:
        temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")
    except (OSError, UnicodeEncodeError) as exc:
        raise StoreUnreadable(target, f"{type(exc).__name__}: {exc}") from None
    try:
        _replace_with_retry(str(temporary), str(target), target)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise StoreUnreadable(target, f"the store cannot be replaced: "
                                      f"{type(exc).__name__}: {exc}") from None


def _replace_with_retry(temporary, target, path, seconds=2.0):
    """`os.replace`, retried on a sharing error with the core's own retry loop.

    A reader holding the file open on Windows makes the replace fail for a
    moment; `state_service._retrying` is the loop this core already uses for
    exactly that, so it is asked here rather than written a second time.
    """
    import state_service

    try:
        return state_service._retrying(lambda: os.replace(temporary, target),
                                       path, seconds=seconds)
    except state_service.SpoolBusy as exc:
        raise OSError(str(exc)) from None


def _json_open(state_dir, incident_id, lane, target, rules, session, stamp):
    """Record one open incident in `incidents.json`, never doubling its pair.

    A repeat hit on a pair the JSON already holds open keeps that row, adds the
    rules it lacks, and writes a fresh `hit_id` into it. That `hit_id` is the
    row's **effective id** — its `hit_id` if it has one, else its own `id` — and
    it is what the store finds the later hit by once the store comes back, when
    the row's own id may be an incident the store already closed. The call
    returns the row under that effective id, so the id it returns is the one the
    hit is found and closed under afterwards.
    """
    store = _store()
    data = _load(state_dir)
    held = None
    for row in data["incidents"]:
        if row.get("status") == "open" and row.get("lane") == str(lane) and (
                row.get("target") == str(target)
                or store.same_target(row.get("target"), target)):
            held = row
            break
    if held is None:
        held = {"schema": SCHEMA, "id": incident_id, "opened_at": stamp,
                "lane": str(lane),
                "session": str(session) if session is not None else None,
                "target": str(target), "rules": sorted(set(rules)),
                "status": "open", "closed": None}
        data["incidents"].append(held)
    else:
        held["rules"] = sorted(set(store.rules_list(held.get("rules"))) | set(rules))
        held["hit_id"] = incident_id
    _save(state_dir, data)
    return dict(held, id=store.effective_id(held))


def _json_close(state_dir, incident_id, record, source_id, at):
    """Close the row this id is the effective id of (a repeat hit's `hit_id`)."""
    store = _store()
    data = _load(state_dir)
    for row in data["incidents"]:
        if store.effective_id(row) != str(incident_id):
            continue
        if row.get("status") == "closed":
            raise ValueError(f"incident {incident_id} is already closed")
        row["status"] = "closed"
        row["closed"] = {"at": _now(at), "record": str(record),
                         "source_id": str(source_id), "role": ROLE_OWNER,
                         "channel": OWNER_CHANNEL_ASSURANCE}
        _save(state_dir, data)
        return dict(row, id=str(incident_id))
    for row in data["incidents"]:
        if incident_id in (str(row.get("id")), str(row.get("hit_id") or "")):
            raise ValueError(
                f"incident {incident_id} is the row of "
                f"{store.effective_id(row)!r}: a repeat hit has its own id, and "
                f"{store.effective_id(row)} is the one this row is closed by")
    raise KeyError(f"unknown incident {incident_id!r}")


# ---------------------------------------------------------------------------
# The gates: the store or a refusal, never "no incidents"
# ---------------------------------------------------------------------------

def open_incidents(state_dir, lane=None):
    """Every open incident, optionally for one lane; a store out of force refuses."""
    path = _control_path(state_dir)
    store = _store()
    schema = _schema()
    if not path.exists():
        raise StoreUnreadable(path, (
            "no incident store: control.db is not there, and a missing store is "
            "not 'no incidents'"))
    try:
        conn = store.open_store(path)
    except (schema.SchemaRefused, store.StoreUnreadable, sqlite3.Error) as exc:
        raise StoreUnreadable(path, _detail(exc)) from None
    try:
        return [_row_dict(row) for row in store.open_incidents(conn, lane=lane)]
    except schema.IncidentsUnmigrated:
        raise
    except (schema.SchemaRefused, store.StoreUnreadable, sqlite3.Error) as exc:
        raise StoreUnreadable(path, _detail(exc)) from None
    finally:
        conn.close()


def _refusing():
    """The exceptions a gate turns into 'blocked'."""
    return (_store().StoreUnreadable, StoreUnreadable,
            _schema().IncidentsUnmigrated, _schema().SchemaRefused,
            sqlite3.Error)


def lane_blocked(state_dir, lane):
    """True when the lane is blocked — a store out of force blocks too."""
    try:
        return bool(open_incidents(state_dir, lane=lane))
    except _refusing():
        return True


def require_lane(state_dir, lane):
    try:
        blocked = open_incidents(state_dir, lane=lane)
    except _refusing() as exc:
        raise LaneBlocked(lane, [], reason=str(exc)) from None
    if blocked:
        raise LaneBlocked(lane, [row["id"] for row in blocked])


def require_custody(state_dir, lane=None, target=None):
    """Refuse a custody placement for a blocked lane or a tainted artifact."""
    if lane is not None:
        try:
            require_lane(state_dir, lane)
        except LaneBlocked as exc:
            raise CustodyRefused(
                lane, target,
                exc.reason or f"lane blocked by {list(exc.incident_ids)}") from None
    if target is not None:
        store = _store()
        try:
            rows = open_incidents(state_dir)
        except _refusing() as exc:
            raise CustodyRefused(lane, target, str(exc)) from None
        for row in rows:
            held = row.get("target")
            if held and store.same_target(held, target):
                raise CustodyRefused(
                    lane, target,
                    f"the artifact is under open incident {row['id']}")


# ---------------------------------------------------------------------------
# The writers: the store when it is in force, the JSON record until then
# ---------------------------------------------------------------------------

def _rollback(conn):
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _with_note(exc, json_path):
    """A refusal after the JSON row was written says where the row is recorded."""
    if not isinstance(exc, Exception):
        return exc
    store = _store()
    if not isinstance(exc, (store.WriteRefused, store.StoreUnreadable,
                            StoreUnreadable, sqlite3.Error,
                            _schema().IncidentsUnmigrated)):
        return exc
    note = (f"{_detail(exc)}; the hit is recorded in {json_path} — that row is "
            f"the record of it")
    if isinstance(exc, store.WriteRefused):
        return store.WriteRefused(json_path, getattr(exc, "code", ""), note)
    return StoreUnreadable(json_path, note)


def _follow_open(state_dir, row, lane, target, rules, session, at):
    """After a JSON write: `control.db` appeared, so follow its marker, same id.

    A store that already holds this id **closed** is another incident — the JSON
    row was opened after that one closed — so the new hit gets a new id rather
    than reopening a closed row the store will not reopen.
    """
    path = _control_path(state_dir)
    if not path.exists():
        return row
    store = _store()
    try:
        conn = _connection(path, write=True)
    except BaseException as exc:
        raise _with_note(exc, store_path(state_dir)) from None
    try:
        try:
            if store.marker(conn) == "control.db":
                held = store.incident(conn, row["id"])
                wanted = row["id"]
                if held is not None and held["status"] == "closed":
                    wanted = _new_id()
                row = _row_dict(store.open_incident(
                    conn, wanted, lane, target, rules, session=session,
                    at=_now(at)))
            conn.execute("COMMIT")
        except BaseException as exc:
            _rollback(conn)
            raise _with_note(exc, store_path(state_dir)) from None
    finally:
        conn.close()
    return row


def open_incident(state_dir, lane, target, rules, session=None, at=None):
    """Record a new open incident and return it (one store, one transaction)."""
    lane = _text(lane, "lane")
    target = _text(target, "target")
    for name, value in (("lane", lane), ("target", target)):
        if not value.strip():
            raise ItemRefused("incident_text_invalid",
                              f"the {name} is empty: an incident names the lane "
                              f"and the target it blocks")
    session = None if session is None else _text(session, "session")
    path = _control_path(state_dir)
    stamp = _now(at)
    incident_id = _new_id()
    rules = sorted(set(rules))
    if not path.exists():
        with _exclusive(state_dir):
            row = _json_open(state_dir, incident_id, lane, target, rules,
                             session, stamp)
        return _follow_open(state_dir, row, lane, target, rules, session, at)
    store = _store()
    conn = _connection(path, write=True)
    try:
        try:
            if store.marker(conn) == "control.db":
                row = _row_dict(store.open_incident(
                    conn, incident_id, lane, target, rules, session=session,
                    at=stamp))
            else:
                with _exclusive(state_dir):
                    row = _json_open(state_dir, incident_id, lane, target,
                                     rules, session, stamp)
            conn.execute("COMMIT")
        except BaseException as exc:
            _rollback(conn)
            raise _typed(exc, path) from None
    finally:
        conn.close()
    return row


def _follow_close(state_dir, row, incident_id, record, source_id, at):
    """After a JSON close: `control.db` appeared, so close it there as well.

    A store that already holds this incident **closed** because an import carried
    that very row is this close, not a second one: the same record and the same
    source id mean success, and any other record stays "already closed".
    """
    path = _control_path(state_dir)
    if not path.exists():
        return row
    store = _store()
    try:
        conn = _connection(path, write=True)
    except BaseException as exc:
        raise _with_note(exc, store_path(state_dir)) from None
    try:
        try:
            if store.marker(conn) == "control.db":
                try:
                    row = _row_dict(store.close_incident(
                        conn, incident_id, record, source_id, at=_now(at)))
                except ValueError:
                    held = store.incident(conn, incident_id)
                    if (held is None or held.get("status") != "closed"
                            or held.get("close_record") != str(record)
                            or held.get("close_source_id") != str(source_id)):
                        raise
                    row = _row_dict(held)
            conn.execute("COMMIT")
        except BaseException as exc:
            _rollback(conn)
            raise _with_note(exc, store_path(state_dir)) from None
    finally:
        conn.close()
    return row


def close(state_dir, incident_id, record, source_id, role="agent", at=None):
    """Close one incident with an owner record bound to *this* incident.

    The checks this can make: the caller's role is the owner's, the record is
    non-empty and names the incident id, and the source id is a non-empty
    channel id that is not the incident id itself. What it cannot make, under
    one login, is that the record is yours: the role is a string the caller
    supplies (plan 3.1), so this channel is recorded as `possible`, never as a
    refusal, and the harness reports it that way.
    """
    if role != ROLE_OWNER:
        raise OwnerOnly(f"incident {incident_id} can only be closed by the "
                        f"owner, not by {role!r}")
    if not record or not str(record).strip():
        raise RecordRequired("a close needs the record text")
    if str(incident_id) not in str(record):
        raise RecordNotBound(f"the record must name incident {incident_id}")
    if not source_id or not str(source_id).strip():
        raise RecordRequired("a close needs the owner channel's source id")
    if str(source_id) == str(incident_id):
        raise RecordRequired("the source id must be the owner channel's id, "
                             "not the incident id")
    _text(record, "close record")
    _text(source_id, "source id")
    path = _control_path(state_dir)
    if not path.exists():
        with _exclusive(state_dir):
            row = _json_close(state_dir, incident_id, record, source_id, at)
        return _follow_close(state_dir, row, incident_id, record, source_id, at)
    store = _store()
    conn = _connection(path, write=True)
    try:
        try:
            if store.marker(conn) == "control.db":
                row = _row_dict(store.close_incident(
                    conn, incident_id, record, source_id, at=_now(at)))
            else:
                with _exclusive(state_dir):
                    row = _json_close(state_dir, incident_id, record, source_id,
                                      at)
            conn.execute("COMMIT")
        except BaseException as exc:
            _rollback(conn)
            raise _typed(exc, path) from None
    finally:
        conn.close()
    return row


def scan_transcript(state_dir, path, lane, session=None, engine=None,
                    policy=None, at=None, target=None):
    """The STO-4 entry point: scan an artifact, open an incident on a hit.

    Returns the incident (new or the still-open one for the same file) or None
    for a clean scan. An unreadable artifact raises ScanRefused: custody of
    something that could not be scanned is not allowed either way. A hit that
    cannot be recorded (a store present and unusable) raises the store's typed
    refusal — it never returns None and never reports success.

    `path` is the file whose bytes are scanned; `target` is the artifact the
    incident names, for the case STO-4 requires: the scan runs on a **staged
    copy** outside custody and the incident names the host's own log it came
    from (a target that no longer exists, the staging file, blocks nothing).
    """
    if engine is None:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location(
            "_incidents_scan_engine", os.path.join(here, "scan_engine.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        engine = module
    if policy is not None:
        # A `data_policy` is validated here as well: a scan asked to run under
        # an unwired or malformed policy is refused, not run with defaults.
        policy = engine.validate_policy(policy)
    allow = (policy or {}).get("allow")
    markers = (policy or {}).get("allow_markers")
    result = engine.scan_file(path, allow=allow, allow_markers=markers)
    if result.failed:
        raise ScanRefused(path, result.failures)
    if not result.findings:
        return None
    return open_incident(state_dir, lane=lane, target=target or path,
                         rules=result.rules, session=session, at=at)
