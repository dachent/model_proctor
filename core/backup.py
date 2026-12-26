#!/usr/bin/env python3
"""backup — the hourly backup, the restore, the schema change, the rebuild.

The backup is the SQLite backup API, never a file copy: a `control.db` in WAL
mode keeps committed rows in `-wal`, and copying the main file alone loses them
(`test_backup.py::BackupApi.test_the_backup_api_copies_what_a_file_copy_loses`).

Rules this module holds, each with a case that fails when it is broken:

  * **`take` writes to temporary names and renames only when everything is
    whole.** The source's event count and chain head are read in one read
    snapshot, so a writer that commits during the copy cannot move the ground
    under it and the backup succeeds while others write. The copy is opened
    through the shipped open function and checked — `integrity_check`, the
    schema, the chain, and the count and head of the snapshot — then hashed; its
    record is written under a temporary name, and only then are the copy and the
    record renamed into place. Any failure leaves nothing at the final names. A
    file at the destination without a record beside it is the leftover of an
    interrupted take: the next take names it (in its event payload), removes it
    and works. Temporary copies older than a day are swept by the next take. A
    take inside an open write transaction refuses at once.
  * **a restore needs the governor stopped.** The restore replaces the store a
    running governor is writing to: a writer that commits between the copy and
    the replace would lose that commit, and a reader holding the file keeps the
    trio from moving (the restore then refuses and puts everything back). Stop
    the governor, take the drill, start it again — that is the only sequence in
    which "the restored store is the store" is a fact.
  * **`restore` verifies before it writes, and verifies again after.** A backup
    with a non-empty `-wal` or `-shm` beside it is refused (the file and its
    sidecar would disagree with the record). The record's sha256, the chain, and
    the event count and head must match; a store older than the record, or an
    altered one, refuses. The drill record is encoded before the target is
    touched, and written into the copy — not the target — so nothing about the
    target is decided after it was replaced. The target's **file and both
    sidecars** are moved aside as the kept copy (a corrupt one included) whether
    or not the main file is there, each move appended to the list as it happens,
    and on any failure every file that moved is moved back; if a move back also
    fails the refusal names exactly which file lies where. After the replace the
    restored store is opened and compared with the record — integrity, chain,
    count and head — and only then is `passed` returned.
  * **`change_schema` leaves the original byte-identical.** `prepare` writes
    the backup and its record and settles the store's WAL — the last write the
    old release sees — and the change then measures the file, migrates a copy
    and measures it again. Success and failure are reported as they are
    (`ChangeRecord.ok`), never as "unchanged" when the bytes moved. **An upgrade
    is prepared by the OLD release**: `prepare` there, then `change_schema` here
    with that record; without it a change that moves the version refuses
    `upgrade_required`.
  * **`rebuild_table` is the recipe from `docs/steps/S2-P02.md`.** It works on
    every guarded table, with rows and child rows in it, from a store opened by
    the shipped function: the guards are lifted, the table is recreated from its
    own stored DDL (no `RENAME`, so the DDL text is unchanged), the rows are
    copied both ways with an explicit column list (a generated column is not
    written), the guards are put back, and `foreign_key_check` runs. The
    savepoint is taken *inside* the try and `foreign_keys` is restored in a
    `finally`, so a failure at any point leaves the original with all its
    guards and the pragma on.

No public call answers with a raw exception: an `OSError`, a `sqlite3` error, a
busy store, an unencodable string or a closed connection becomes a documented
refusal with the thing that helps.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema as schema  # noqa: E402

RECORD_SUFFIX = ".record.json"
TEMP_PREFIX = ".tmp-"
TEMPORARY_MAX_AGE_S = 24 * 60 * 60


class BackupRecord(NamedTuple):
    """One backup: what it is, where it is, what it hashed to, what it holds."""

    backup_id: str
    path: str
    sha256: str
    bytes: int
    integrity_ok: int
    events: int = 0
    head: str = ledger.EMPTY_HEAD
    source: str = ""            # the store this backup was taken from (S3)


class RestoreRecord(NamedTuple):
    """One restore drill row."""

    drill_id: str
    backup_id: Optional[str]
    outcome: str
    notes: str


class ChangeRecord(NamedTuple):
    """One schema change: what happened to which file, and why when it failed."""

    ok: bool
    old_path: str
    new_path: str
    version_from: int
    version_to: int
    backup_path: str
    backup_id: str
    error: str


# ---------------------------------------------------------------------------
# Public calls never answer with a raw error
# ---------------------------------------------------------------------------

def _is_busy(error):
    text = str(error).lower()
    return "locked" in text or "busy" in text


def _guarded(call):
    """A public call answers with a documented refusal, never a raw error."""

    def wrapper(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except (OSError, sqlite3.Error, UnicodeError, ValueError) as exc:
            raise ifc.InterfaceRefused(
                "backup", call.__name__,
                ifc.LOCK_HELD if _is_busy(exc) else ifc.SCHEMA_REFUSED,
                "%s: %s" % (type(exc).__name__, exc)) from None

    wrapper.__name__ = call.__name__
    wrapper.__doc__ = call.__doc__
    wrapper.__wrapped__ = call
    return wrapper


def _encode(value, call, name):
    """The text as it will be stored, encoded now (a lone surrogate refuses)."""
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ifc.InterfaceRefused(
            "backup", call, ifc.REQUEST_INVALID,
            f"{name} cannot be encoded as UTF-8 ({exc}); nothing was written"
        ) from None
    return value


# ---------------------------------------------------------------------------
# Files beside a store
# ---------------------------------------------------------------------------

def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stamp(at=None):
    """One timestamp, safe as a file name on Windows (`:` is not)."""
    text = str(at) if at is not None else time.strftime("%Y%m%dT%H%M%S")
    return "".join(character if character.isalnum() or character in "T._-"
                   else "-" for character in text)


def _sidecars(path):
    return [Path(str(path) + suffix) for suffix in ("-wal", "-shm")]


def _sidecar_paths(path):
    """The store's own trio: the file and the two sidecars, by name."""
    path = Path(path)
    return [path] + _sidecars(path)


def _drop(path):
    """Remove one file and its sidecars, never following a reparse point."""
    for member in _sidecar_paths(path):
        try:
            if member.is_symlink() or member.exists():
                member.unlink()
        except OSError:
            pass


def _record_path(backup_path):
    return Path(str(backup_path) + RECORD_SUFFIX)


def _record_text(record):
    return json.dumps({
        "backup_id": record.backup_id, "path": record.path,
        "sha256": record.sha256, "bytes": record.bytes,
        "events": record.events, "head": record.head}, indent=2)


def _write_record(record, path=None):
    """The record, written under `path` (a temporary name) or its own name."""
    target = Path(path) if path is not None else _record_path(record.path)
    target.write_text(_record_text(record), encoding="utf-8")
    return target


def _read_record(backup_path):
    path = _record_path(backup_path)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise schema.SchemaRefused("record_unreadable", backup_path,
                                   "the record beside the backup is not JSON")
    needed = ("sha256", "bytes", "events", "head")
    if not isinstance(raw, dict) or any(key not in raw for key in needed):
        raise schema.SchemaRefused("record_unreadable", backup_path,
                                   "the record beside the backup is incomplete")
    if not isinstance(raw["sha256"], str) or not isinstance(raw["head"], str) \
            or isinstance(raw["events"], bool) \
            or not isinstance(raw["events"], int) \
            or isinstance(raw["bytes"], bool) \
            or not isinstance(raw["bytes"], int):
        raise schema.SchemaRefused(
            "record_unreadable", backup_path,
            "the record beside the backup is of the wrong shape: sha256 and "
            "head are text, events and bytes are whole numbers")
    return raw


#: Anything beside the store that means "a store is here": a record, a WAL, a
#: shared-memory file or a rollback journal.
_SIDECARS = ("-wal", "-shm", "-journal")


def _occupied(dest):
    return any(Path(str(dest) + suffix).exists()
               for suffix in ("",) + _SIDECARS)


def _describe(dest):
    """What lies at a path a take was pointed at, in words, without changing it."""
    dest = Path(dest)
    record = _record_path(dest)
    try:
        recorded = _read_record(dest) if record.exists() else None
    except schema.SchemaRefused:
        return "a record that cannot be read"
    if recorded is not None:
        return "a recorded backup (its record is beside it)"
    if record.exists():
        return "a record without the store it names"
    members = [Path(str(dest) + suffix) for suffix in ("",) + _SIDECARS
               if Path(str(dest) + suffix).exists()]
    if not members:
        return "nothing"
    stated = []
    for member in members:
        try:
            info = member.stat()
            stated.append("%s (%d bytes, %s)"
                          % (member.name, info.st_size,
                             time.strftime("%Y-%m-%dT%H:%M:%S",
                                           time.localtime(info.st_mtime))))
        except OSError:
            stated.append(member.name)
    return "a file without a record: " + ", ".join(stated)


_OUR_TEMP = re.compile(r"^\.tmp-[0-9a-f]{12}-")


def _is_ours(name):
    """Our own temporary name and nothing else: `.tmp-<12 hex>-...`."""
    return bool(_OUR_TEMP.match(name))


def _sweep(*directories):
    """Remove our own temporary files older than a day, and nothing else.

    A `.tmp-<12 hex>-...` file older than a day cannot belong to a live take (a
    take holds its copy for seconds), so it is removed -- in the destination's
    folder and in the store's own folder. **Nothing at a destination is ever
    deleted**: a store or a record there is the caller's, and a take that finds
    one refuses and says what it is.
    """
    swept = []
    entries = []
    for directory in directories:
        if directory is None:
            continue
        try:
            entries.extend(Path(directory).iterdir())
        except OSError:
            continue
    deadline = time.time() - TEMPORARY_MAX_AGE_S
    for entry in entries:
        name = entry.name
        if not _is_ours(name):
            continue
        try:
            if entry.stat().st_mtime > deadline:
                continue
        except OSError:
            continue
        _drop(entry)
        swept.append(name)
    return swept


# ---------------------------------------------------------------------------
# Reading and checking a copy
# ---------------------------------------------------------------------------

def _database_path(conn):
    """The file behind `main` on this connection, or None for a memory store."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        if row[1] == "main" and row[2]:
            return row[2]
    return None


def _snapshot(store):
    conn = store.connection()
    seq, head = store.chain_head(conn)
    return int(seq), head


def _inspect(path):
    """Integrity, schema, chain, and the count and head of the store at `path`."""
    copy = schema.open_control(path, create=False)
    try:
        schema.verify(copy)
        schema.verify_schema(copy)
        reader = ledger.Ledger(conn=copy)
        reader.verify_chain(copy)
        seq, head = reader.chain_head(copy)
    finally:
        copy.close()
    return int(seq), head


def _check_copy(path, events, head):
    """Open the copy through the shipped function and check it is that snapshot."""
    seq, got = _inspect(path)
    if int(seq) != int(events) or got != head:
        raise schema.SchemaRefused(
            "backup_incomplete", path,
            f"the copy holds {seq} events at head {got[:12]}, the source "
            f"{events} at {head[:12]}")
    return int(seq), got


def _forget_lease_processes(path):
    """The copy's lease process rows are another machine's evidence; drop them.

    A backup may be restored on a second machine (the plan's one-store-one-machine
    rule says it should not, and the file cannot say where it came from). The
    rows name that machine's pids and creation times; here a foreign owner's pid
    is free or younger, so `_state_of` reads it dead and
    `reclaim(dead_owner=True)` would clear a lease whose owner is alive there —
    two writers on one repo. With the rows gone a held lease is UNREADABLE
    ("records no process, so its death cannot be shown"), so it stays held until
    its owner or the lead's release_overdue frees it. The event chain is not
    touched: only the rows.
    """
    copy = schema.open_control(path, create=False)
    try:
        copy.execute("DELETE FROM lease_processes")
        copy.commit()
    finally:
        copy.close()


# ---------------------------------------------------------------------------
# take
# ---------------------------------------------------------------------------

@_guarded
def take(store, dest, at=None, backup_id=None):
    """Copy a live store into `dest` from **one read snapshot** and record it.

    The copy runs inside a read transaction on the source, so a writer that
    commits while the copy is running cannot move the ground under it. The copy
    is opened through the shipped open function and checked — integrity, schema,
    chain, and the count and head of the snapshot — then hashed; the record is
    written under a temporary name; and only then are the copy and the record
    renamed into place.
    """
    dest = Path(dest)
    if not hasattr(store, "connection"):
        raise ifc.InterfaceRefused("backup", "take", ifc.ARGUMENT_MISSING,
                                   "a store with a connection is required")
    source = store.connection()
    try:
        if source.in_transaction:
            raise ifc.InterfaceRefused(
                "backup", "take", ifc.LOCK_HELD,
                "the store has an open write transaction; a backup of it would "
                "either block or take an uncommitted image")
    except sqlite3.Error as exc:
        raise ledger._store_refusal("take", exc) from None
    live = _database_path(source)
    try:
        if live is not None and dest.resolve() == Path(live).resolve():
            raise ifc.InterfaceRefused(
                "backup", "take", ifc.ARGUMENT_MISSING,
                "a store cannot be backed up onto itself")
    except OSError:
        pass
    if _occupied(dest) or _record_path(dest).exists():
        raise schema.SchemaRefused(
            "store_exists", dest,
            "the backup path already holds %s; nothing at it was touched"
            % _describe(dest))
    if backup_id is not None and source.execute(
            "SELECT 1 FROM backups WHERE id=?", (backup_id,)).fetchone():
        raise ifc.InterfaceRefused("backup", "take", ifc.DUPLICATE_EVENT,
                                   f"backup {backup_id!r} is already recorded")
    dest.parent.mkdir(parents=True, exist_ok=True)
    swept = _sweep(dest.parent,
                   Path(_database_path(source) or dest).parent)
    temporary = dest.with_name("%s%s-%s" % (TEMP_PREFIX, uuid.uuid4().hex[:12],
                                            dest.name))
    record_name = _record_path(dest).with_name(
        "%s%s-record.json" % (TEMP_PREFIX, uuid.uuid4().hex[:12]))
    source.execute("BEGIN")
    try:
        events, head = _snapshot(store)
        created = schema.open_control(temporary, create=True, at=at)
        try:
            source.backup(created)
        except sqlite3.Error as exc:
            raise schema.SchemaRefused("backup_failed", dest,
                                       f"{type(exc).__name__}: {exc}") from None
        finally:
            created.close()
        _check_copy(temporary, events, head)
    except BaseException:
        try:
            source.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        _drop(temporary)
        raise
    try:
        source.execute("COMMIT")
    except sqlite3.Error:
        pass
    digest = _sha256_file(temporary)
    size = temporary.stat().st_size
    backup_id = backup_id or "backup-" + uuid.uuid4().hex[:12]
    record = BackupRecord(backup_id, str(dest), digest, size, 1, events, head,
                          str(_database_path(source) or ""))
    placed = []
    try:
        _write_record(record, record_name)
    except BaseException:
        _drop(temporary)
        _drop(record_name)
        raise
    try:
        # `os.rename`, never `os.replace`: if anything appeared at the
        # destination after the check, this refuses instead of replacing it
        os.rename(str(temporary), str(dest))
        placed.append(dest)
        os.rename(str(record_name), str(_record_path(dest)))
        placed.append(_record_path(dest))
    except OSError as exc:
        for path in placed:
            try:
                Path(path).unlink()
            except OSError:
                pass
        _drop(temporary)
        _drop(record_name)
        if isinstance(exc, FileExistsError):
            raise schema.SchemaRefused(
                "store_exists", dest,
                "something appeared at the backup path between the check and "
                "the rename; it was left alone and nothing of this take was "
                "kept") from None
        raise ledger._store_refusal("take", exc) from None
    except BaseException:
        _drop(temporary)
        _drop(record_name)
        raise
    recorded = _read_record(dest)
    if recorded is None or recorded.get("sha256") != digest:
        # two takes met at one destination: this one's copy is not the one the
        # record names, so it says so rather than reporting success
        raise schema.SchemaRefused(
            "store_exists", dest,
            "two takes met at this destination; the record beside it does not "
            "name this copy, so nothing is registered for it")
    try:
        with store.unit(source):
            source.execute(
                "INSERT INTO backups(id, at, path, sha256, bytes, integrity_ok) "
                "VALUES(?, ?, ?, ?, ?, 1)",
                (backup_id, at or "", str(dest), digest, size))
            store.append(source, ifc.Event(
                event_id="backup:%s:create:1" % backup_id, kind="backup",
                entity_type="backup", entity_id=backup_id, at=ledger._clock(at),
                sha256=digest, payload={"path": str(dest), "bytes": size,
                                        "events": events, "head": head,
                                        "swept": swept}), 0)
    except BaseException:
        # nothing records this copy, so a take that could not record it leaves
        # nothing at the final name ("a failure leaves no file at the final name")
        _drop(dest)
        _drop(_record_path(dest))
        raise
    return record


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------

def _move_aside(target, aside, moved):
    """Move the target's file and sidecars to `aside...`, appending as it goes.

    `moved` is the caller's list and is appended to **after each** successful
    move, so a failure half way through still knows what to put back.
    """
    for source in _sidecar_paths(target):
        if not source.exists():
            continue
        destination = Path(str(aside) + source.name[len(Path(target).name):])
        os.replace(str(source), str(destination))
        moved.append((source, destination))
    return moved


def _move_back(moved):
    """Put every moved file back, **the main file first**; return what lies where.

    A move that fails stops the undo (the next file may depend on this one), and
    the caller's refusal names every file that is still out of place and where
    it lies, so a person can put the store back by hand.
    """
    stuck = []
    stopped = False
    for source, destination in moved:
        # the main file may be occupied by the copy that was just put there, so
        # every moved file is moved back unconditionally (and `os.replace`
        # overwrites that copy). A move that fails stops the undo, and the ones
        # not tried are reported with it: the caller must never say "left as it
        # was" while a file is still away.
        if stopped:
            stuck.append((source, destination))
            continue
        try:
            os.replace(str(destination), str(source))
        except OSError:
            stopped = True
            stuck.append((source, destination))
    return stuck


@_guarded
def restore(backup_path, target, at=None, replace=False, backup_id=None,
            drill_id=None):
    """Write `backup_path` over `target`, atomically, after checking it."""
    backup_path = Path(backup_path)
    target = Path(target)
    if not backup_path.exists():
        raise schema.SchemaRefused("store_missing", backup_path,
                                   "there is no backup at that path")
    if target.resolve() == backup_path.resolve():
        raise ifc.InterfaceRefused("backup", "restore", ifc.ARGUMENT_MISSING,
                                   "a backup cannot be restored onto itself")
    if target.exists() and not replace:
        raise ifc.InterfaceRefused(
            "backup", "restore", ifc.SCHEMA_REFUSED,
            f"{target} already holds a file; replace=True is the caller's "
            "deliberate act")
    # everything that could refuse on the way *in* refuses before the target is
    # touched, including a string that cannot be stored
    drill_id = _encode(drill_id or "drill-" + uuid.uuid4().hex[:12], "restore",
                       "the drill id")
    keep_at = ledger.utc_text("backup", "restore", "the time",
                              _encode(at, "restore", "the time"))
    kept_backup_id = None if backup_id is None else _encode(
        backup_id, "restore", "the backup id")
    # A `-wal` beside the backup holds committed pages the record's hash does not
    # cover, so the file cannot be vouched for: refused. A `-shm` carries no
    # page data, and a killed or a read-only reader leaves one behind (a normal
    # close removes it), so refusing a `-shm` would refuse a backup that a
    # crashed reader merely touched.
    wal = Path(str(backup_path) + "-wal")
    try:
        wal_size = wal.stat().st_size
    except OSError:
        wal_size = 0
    if wal_size:
        raise schema.SchemaRefused(
            "backup_altered", backup_path,
            f"the backup has a non-empty {wal.name}: pages written beside it are "
            f"not covered by the record, so the file cannot be vouched for")
    recorded = _read_record(backup_path)
    if recorded is None:
        raise schema.SchemaRefused(
            "record_missing", backup_path,
            "a restore needs the record beside the backup: without its sha256, "
            "count and head the file cannot be told from another")
    digest = _sha256_file(backup_path)
    if recorded["sha256"] != digest:
        raise schema.SchemaRefused(
            "backup_altered", backup_path,
            f"the backup hashes to {digest}, not the {recorded['sha256']} its "
            f"record names")
    events, head = _inspect(backup_path)
    if int(events) < int(recorded["events"]):
        raise ifc.InterfaceRefused(
            "backup", "restore", ifc.SCHEMA_REFUSED,
            f"the backup is older than its record: {events} events, "
            f"{recorded['events']} recorded")
    if int(events) != int(recorded["events"]) or head != recorded["head"]:
        raise schema.SchemaRefused(
            "backup_altered", backup_path,
            f"the backup holds {events} events at head {head[:12]}; its record "
            f"names {recorded['events']} at {str(recorded['head'])[:12]}")

    temporary = target.with_name("%s%s-%s" % (TEMP_PREFIX, uuid.uuid4().hex[:12],
                                              target.name))
    moved = []
    kept = None
    existed = target.exists()
    try:
        source = schema.open_control(backup_path, create=False)
        try:
            created = schema.open_control(temporary, create=True, at=at)
            try:
                source.backup(created)
            finally:
                created.close()
        finally:
            source.close()
        _check_copy(temporary, events, head)
        # the process rows are the source machine's; a restored lease's death
        # cannot be shown here (see `_forget_lease_processes`)
        _forget_lease_processes(temporary)
        # the drill goes into the copy, never into the target: nothing about the
        # target is decided after it was replaced
        final_events, final_head = _write_drill(
            temporary, drill_id, keep_at, kept_backup_id)
        kept = target.with_name(target.name + ".replaced-" + _stamp(at))
        if kept.exists():
            kept = target.with_name(target.name + ".replaced-" + _stamp(at)
                                    + "-" + uuid.uuid4().hex[:6])
        try:
            _move_aside(target, kept, moved)
            os.replace(str(temporary), str(target))
        except OSError as error:
            stuck = _move_back(moved)
            raise schema.SchemaRefused(
                "restore_failed", target, _lying_where(error, stuck)) from None
        # ... and the restored store is read back before it is called "passed"
        try:
            seq, got = _inspect(target)
            if int(seq) != int(final_events) or got != final_head:
                raise schema.SchemaRefused(
                    "restore_failed", target,
                    f"the restored store holds {seq} events at head {got[:12]}; "
                    f"the copy held {final_events} at {final_head[:12]}")
        except BaseException as error:
            stuck = _move_back(moved)
            if not existed:
                # there was no target before: the new file must not be left as
                # one now. Only the main file: the sidecars of the *old* store
                # were just moved back and are not this copy's.
                try:
                    Path(target).unlink()
                except OSError:
                    pass
            error_detail = _lying_where(error, stuck)
            raise schema.SchemaRefused("restore_failed", target,
                                       error_detail) from None
        return RestoreRecord(drill_id, kept_backup_id, "passed",
                             "restored through the backup API and verified")
    except BaseException:
        _drop(temporary)
        raise


def _lying_where(error, stuck):
    """The detail of a failed restore: what refused, and where a file lies."""
    detail = str(error)
    if stuck:
        detail += "; these files could not be put back: " + ", ".join(
            "%s lies at %s" % (source, destination)
            for source, destination in stuck)
    else:
        detail += "; the target was left as it was, sidecars included"
    return detail


def _write_drill(path, drill_id, at, backup_id):
    """Write the drill row into `path` and return its count and head."""
    store = ledger.Ledger.open(path)
    try:
        conn = store.connection()
        notes = "restored through the backup API and verified"
        if backup_id is not None and conn.execute(
                "SELECT 1 FROM backups WHERE id=?", (backup_id,)).fetchone() is None:
            notes += "; backup id %s was not in the copy" % backup_id
            backup_id = None
        with store.unit(conn):
            conn.execute(
                "INSERT INTO restore_drills(id, at, backup_id, outcome, notes) "
                "VALUES(?, ?, ?, 'passed', ?)",
                (drill_id, at, backup_id, notes))
            store.append(conn, ifc.Event(
                event_id="restore_drill:%s:create:1" % drill_id,
                kind="restore", entity_type="restore_drill",
                entity_id=drill_id, at=ledger._clock(at),
                payload={"outcome": "passed", "backup_id": backup_id}), 0)
        return store.chain_head(conn)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# prepare and change_schema
# ---------------------------------------------------------------------------

def _check_prepared(path, prepared):
    """The record must be this store's, its file must be there and match (S3)."""
    if not isinstance(prepared, BackupRecord):
        raise schema.SchemaRefused(
            "upgrade_required", path,
            "`prepared` is not a backup record; it must be what `prepare` "
            "returned for this store")
    if not prepared.source or Path(prepared.source).resolve() != Path(path).resolve():
        raise schema.SchemaRefused(
            "upgrade_required", path,
            "the record was taken from %r, not from this store"
            % (prepared.source or "another store"))
    backup_path = Path(prepared.path)
    if not backup_path.exists():
        raise schema.SchemaRefused(
            "upgrade_required", path,
            "the record's file %s is gone; prepare again on the old release"
            % backup_path)
    digest = _sha256_file(backup_path)
    if digest != prepared.sha256:
        raise schema.SchemaRefused(
            "upgrade_required", path,
            "the record's file hashes to %s, not the %s it recorded"
            % (digest, prepared.sha256))


@_guarded
def prepare(path, at=None, backups_dir=None, backup_id=None):
    """Back the store up and settle its WAL; returns the backup record."""
    path = Path(path)
    store = ledger.Ledger.open(path)
    try:
        # a uuid part: two takes never meet, and a leftover never blocks the
        # next one (S5)
        dest = Path(backups_dir or path.parent / "backups") / (
            "%s-%s-%s.db" % (path.stem, _stamp(at), uuid.uuid4().hex[:6]))
        record = take(store, dest, at=at, backup_id=backup_id)
        store.connection().execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        store.close()
    return record


@_guarded
def change_schema(path, migrations=None, at=None, backups_dir=None,
                  backup_id=None, prepared=None):
    """Back up, migrate a copy, and leave the original alone whatever happens."""
    path = Path(path)
    if not path.exists():
        raise schema.SchemaRefused("store_missing", path,
                                   "there is no store to change")
    migrations = tuple(migrations or schema.CONTROL_MIGRATIONS)
    wanted = max(one.version for one in migrations)
    current = schema.version_of(path)
    if prepared is None and current is not None and wanted > current:
        raise schema.SchemaRefused(
            "upgrade_required", path,
            "a change from schema version %d to %d is prepared by the OLD "
            "release, not by this one: run `prepare` there, keep the record it "
            "returns, stop that release, and pass the record here as "
            "`prepared`" % (current, wanted))
    if prepared is not None:
        _check_prepared(path, prepared)
        record = prepared
    else:
        record = prepare(path, at=at, backups_dir=backups_dir,
                         backup_id=backup_id)
    # read after the settle: opening a store writes its WAL header once
    version_from = schema.version_of(path)
    before = _sha256_file(path)
    try:
        result = schema.upgrade_with_copy(path, migrations)
    except schema.SchemaRefused as exc:
        after = _sha256_file(path)
        detail = f"{exc.code}: {exc.detail or exc}"
        if after != before:
            detail += (f"; the old file CHANGED during the attempt "
                       f"({before} -> {after})")
        return ChangeRecord(False, str(path), str(path), version_from,
                            version_from, record.path, record.backup_id, detail)
    after = _sha256_file(path)
    if after != before:
        return ChangeRecord(False, str(path), result.new_path, version_from,
                            result.version_to, record.path, record.backup_id,
                            f"the change succeeded but the old file CHANGED "
                            f"({before} -> {after})")
    return ChangeRecord(True, result.old_path, result.new_path,
                        result.version_from, result.version_to, record.path,
                        record.backup_id, "")


# ---------------------------------------------------------------------------
# rebuild_table
# ---------------------------------------------------------------------------

@_guarded
def rebuild_table(conn, table):
    """Rebuild one guarded table on `conn` and put its guards back.

    It refuses inside an open transaction: `PRAGMA foreign_keys` cannot change
    there, so a child row that references the table would make the drop fail.
    """
    if conn.in_transaction:
        raise ifc.InterfaceRefused(
            "backup", "rebuild_table", ifc.LOCK_HELD,
            "a rebuild cannot run inside a transaction: foreign keys cannot be "
            "switched off there")
    objects = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE tbl_name=? AND "
        "sql IS NOT NULL", (table,)).fetchall()
    table_sql = None
    triggers = []
    indexes = []
    for kind, name, sql in objects:
        if kind == "table" and name == table:
            table_sql = sql
        elif kind == "trigger":
            triggers.append(sql)
        elif kind == "index" and not name.startswith("sqlite_"):
            indexes.append(sql)
    if table_sql is None:
        raise schema.SchemaRefused("schema_incomplete",
                                   detail=f"no table {table!r} to rebuild")
    columns = [row[1] for row in conn.execute(
        "PRAGMA table_xinfo(%s)" % _quote(table)).fetchall() if row[6] == 0]
    names = ", ".join(_quote(column) for column in columns)
    # `PRAGMA foreign_keys` cannot change inside a transaction, so it is set
    # around the unit, and a child row of the table does not stop the drop.
    foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    savepoint = "bvh_rebuild_%s" % uuid.uuid4().hex[:8]
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        # the savepoint inside the try: a failure here must still put the
        # pragma back
        conn.execute("SAVEPOINT %s" % savepoint)
        try:
            for kind, name, _sql in objects:
                if kind == "trigger":
                    conn.execute("DROP TRIGGER %s" % _quote(name))
                elif kind == "index" and not name.startswith("sqlite_"):
                    conn.execute("DROP INDEX %s" % _quote(name))
            temporary_table = table + "_rebuild"
            # SQLite stores the text a `ALTER ... RENAME` left as
            # `CREATE TABLE "name"` (quoted), and a table a migration rebuilt
            # that way is as rebuildable as any other: the name is matched in
            # its plain and its quoted spelling, and a text that carries neither
            # is refused rather than created twice under one name.
            seed_ddl, matched = _renamed_ddl(table_sql, table, temporary_table)
            if not matched:
                raise schema.SchemaRefused(
                    "rebuild_failed",
                    detail=f"the stored CREATE of {table!r} does not name the "
                           f"table; nothing is rebuilt from it")
            conn.execute(seed_ddl)
            conn.execute("INSERT INTO %s(%s) SELECT %s FROM %s"
                         % (_quote(temporary_table), names, names, _quote(table)))
            conn.execute("DROP TABLE %s" % _quote(table))
            conn.execute(table_sql)
            conn.execute("INSERT INTO %s(%s) SELECT %s FROM %s"
                         % (_quote(table), names, names, _quote(temporary_table)))
            conn.execute("DROP TABLE %s" % _quote(temporary_table))
            for sql in indexes + triggers:
                conn.execute(sql)
            problems = conn.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise schema.SchemaRefused(
                    "rebuild_failed", detail=f"foreign key violations after the "
                                             f"rebuild of {table}: {problems[:3]}")
            conn.execute("RELEASE %s" % savepoint)
        except BaseException:
            try:
                conn.execute("ROLLBACK TO %s" % savepoint)
                conn.execute("RELEASE %s" % savepoint)
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=%d" % foreign_keys)
    return len(indexes) + len(triggers)


def _quote(name):
    return '"%s"' % name.replace('"', '""')


def _renamed_ddl(table_sql, table, new_name):
    """The stored CREATE with `table` renamed to `new_name`, and whether it matched.

    SQLite keeps the CREATE text a rename produced, and that text quotes the name
    (`CREATE TABLE "remote_write_intents"`), so a plain search for
    `CREATE TABLE <name>` finds nothing and the seed table would be created under
    the table's own name. Both spellings are matched, one replacement only.
    """
    import re
    pattern = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"(?:\"%s\"|`%s`|\[%s\]|%s)" % ((re.escape(table),) * 4), re.I)
    replaced, count = pattern.subn("CREATE TABLE " + _quote(new_name),
                                   table_sql, count=1)
    return replaced, count == 1
