#!/usr/bin/env python3
"""backup — the hourly backup, the restore, the schema change, the rebuild.

The backup is the SQLite backup API, never a file copy: a `control.db` in WAL
mode keeps committed rows in `-wal`, and copying the main file alone loses them
(`test_backup.py::Backup.test_the_backup_api_copies_what_a_file_copy_loses`).

Rules this module holds, each with a case that fails when it is broken:

  * **`take` writes to a temporary name and renames only when the copy is
    whole.** The source's event count and chain head are read before and after
    the copy; a source that moved during it refuses. The copy is opened through
    the shipped open function and checked — `integrity_check`, the schema
    comparison, the chain, and the count and head equal to the snapshot — and
    only then hashed, renamed and recorded, with a `<backup>.record.json`
    beside it. Any failure leaves nothing at the final name. A take inside an
    open write transaction refuses at once instead of hanging on the backup
    API.
  * **`restore` verifies before it writes.** The backup's recorded sha256, its
    chain, and its event count and head must match the record beside it; a store
    older than the record, or altered, refuses. The store it replaces is kept as
    `<target>.replaced-<stamp>`, byte for byte (a corrupt one included), and the
    replacement itself
    goes through a temporary file and `os.replace`, so the target is whole or
    untouched. `replace=True` works over a corrupt target and keeps it.
  * **`change_schema` leaves the original byte-identical.** `prepare` writes
    the backup and its record and settles the store's WAL — the last write the
    old release sees — and the change then measures the file, migrates a copy
    and measures it again. Success and failure are reported as they are
    (`ChangeRecord.ok`), never as "unchanged" when the bytes moved.
  * **`rebuild_table` is the recipe from `docs/steps/S2-P02.md`.** It works on
    every guarded table, with rows and child rows in it, from a store opened by
    the shipped function: the guards are lifted, the table is recreated from its
    own stored DDL (no `RENAME`, so the DDL text is unchanged), the rows are
    copied both ways with an explicit column list (a generated column is not
    written), the guards are put back, and `foreign_key_check` runs. On any
    failure a savepoint restores the original with all its guards.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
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


class BackupRecord(NamedTuple):
    """One backup: what it is, where it is, what it hashed to, what it holds."""

    backup_id: str
    path: str
    sha256: str
    bytes: int
    integrity_ok: int
    events: int = 0
    head: str = ledger.EMPTY_HEAD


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


def _drop_sidecars(path):
    for sidecar in _sidecars(path):
        try:
            sidecar.unlink()
        except OSError:
            pass


def _record_path(backup_path):
    return Path(str(backup_path) + RECORD_SUFFIX)


def _write_record(record):
    _record_path(record.path).write_text(json.dumps({
        "backup_id": record.backup_id, "path": record.path,
        "sha256": record.sha256, "bytes": record.bytes,
        "events": record.events, "head": record.head}, indent=2),
        encoding="utf-8")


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
    return raw


def _snapshot(store):
    conn = store.connection()
    seq, head = store.chain_head(conn)
    return int(seq), head


def _check_copy(path, events, head):
    """Open the copy through the shipped function and check it is that snapshot."""
    copy = schema.open_control(path, create=False)
    try:
        schema.verify(copy)
        schema.verify_schema(copy)
        reader = ledger.Ledger(conn=copy)
        reader.verify_chain(copy)
        seq, got = reader.chain_head(copy)
    finally:
        copy.close()
    if int(seq) != int(events) or got != head:
        raise schema.SchemaRefused(
            "backup_incomplete", path,
            f"the copy holds {seq} events at head {got[:12]}, the source "
            f"{events} at {head[:12]}")
    return int(seq), got


def take(store, dest, at=None, backup_id=None):
    """Copy a live store into `dest` from **one read snapshot** and record it.

    The copy runs inside a read transaction on the source, so a writer that
    commits while the copy is running cannot move the ground under it: the
    backup is the log as of the moment the snapshot began, and it succeeds while
    others write. The copy is opened through the shipped open function and
    checked -- integrity, schema, chain, and the count and head of the snapshot --
    before it is hashed, renamed into place and recorded.
    """
    dest = Path(dest)
    if not hasattr(store, "connection"):
        raise ifc.InterfaceRefused("backup", "take", ifc.ARGUMENT_MISSING,
                                   "a store with a connection is required")
    source = store.connection()
    if source.in_transaction:
        raise ifc.InterfaceRefused(
            "backup", "take", ifc.LOCK_HELD,
            "the store has an open write transaction; a backup of it would "
            "either block or take an uncommitted image")
    if dest.exists():
        raise schema.SchemaRefused("store_exists", dest,
                                   "the backup path already holds a file")
    if backup_id is not None and source.execute(
            "SELECT 1 FROM backups WHERE id=?", (backup_id,)).fetchone():
        raise ifc.InterfaceRefused("backup", "take", ifc.DUPLICATE_EVENT,
                                   f"backup {backup_id!r} is already recorded")
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name(".tmp-%s-%s" % (uuid.uuid4().hex[:12], dest.name))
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
        for leftover in (temporary,) + tuple(_sidecars(temporary)):
            try:
                leftover.unlink()
            except OSError:
                pass
        raise
    try:
        source.execute("COMMIT")
    except sqlite3.Error:
        pass
    digest = _sha256_file(temporary)
    size = temporary.stat().st_size
    os.replace(str(temporary), str(dest))
    backup_id = backup_id or "backup-" + uuid.uuid4().hex[:12]
    record = BackupRecord(backup_id, str(dest), digest, size, 1, events, head)
    _write_record(record)
    with ledger._Unit(source):
        source.execute(
            "INSERT INTO backups(id, at, path, sha256, bytes, integrity_ok) "
            "VALUES(?, ?, ?, ?, ?, 1)",
            (backup_id, at or "", str(dest), digest, size))
        store.append(source, ifc.Event(
            event_id="backup:%s:create:1" % backup_id, kind="backup",
            entity_type="backup", entity_id=backup_id, at=ledger._clock(at),
            sha256=digest, payload={"path": str(dest), "bytes": size,
                                    "events": events, "head": head}), 0)
    return record


def _sidecar_paths(path):
    """The store's own trio: the file and the two sidecars, by name."""
    path = Path(path)
    return [path] + _sidecars(path)


def _move_aside(target, aside):
    """Move the target's file and sidecars to `aside...`, returning what moved.

    A move, not a copy: the kept file is byte for byte what was there, and if
    the replacement fails it is moved straight back, sidecars included.
    """
    moved = []
    for source in _sidecar_paths(target):
        if not source.exists():
            continue
        destination = Path(str(aside) + source.name[len(Path(target).name):])
        os.replace(str(source), str(destination))
        moved.append((source, destination))
    return moved


def _move_back(moved):
    for source, destination in reversed(moved):
        try:
            os.replace(str(destination), str(source))
        except OSError:
            pass


def restore(backup_path, target, at=None, replace=False, backup_id=None,
            drill_id=None):
    """Write `backup_path` over `target`, atomically, after checking it.

    The record beside the backup is required: its sha256, its event count and
    its head are compared with the file. The replacement is built beside the
    target and checked, the target's **file and both sidecars** are moved aside
    as the kept copy, and only then is the new file moved into place; any failure
    moves the trio back, so a failed restore leaves the target whole.
    """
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
    source = schema.open_control(backup_path, create=False)
    try:
        schema.verify(source)
        schema.verify_schema(source)
        reader = ledger.Ledger(conn=source)
        reader.verify_chain(source)
        events, head = reader.chain_head(source)
    finally:
        source.close()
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
    temporary = target.with_name(".tmp-%s-%s" % (uuid.uuid4().hex[:12],
                                                 target.name))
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
        kept = target.with_name(target.name + ".replaced-" + _stamp(at))
        if kept.exists():
            kept = target.with_name(target.name + ".replaced-" + _stamp(at)
                                    + "-" + uuid.uuid4().hex[:6])
        moved = []
        try:
            if target.exists():
                moved = _move_aside(target, kept)
            os.replace(str(temporary), str(target))
        except OSError as error:
            _move_back(moved)
            raise schema.SchemaRefused(
                "restore_failed", target,
                f"the target could not be replaced ({error}); it was left as it "
                f"was, sidecars included") from None
    except BaseException:
        for leftover in (temporary,) + tuple(_sidecars(temporary)):
            try:
                leftover.unlink()
            except OSError:
                pass
        raise
    write_at = at or ""
    drill_id = drill_id or "drill-" + uuid.uuid4().hex[:12]
    restored = ledger.Ledger.open(target)
    try:
        conn = restored.connection()
        notes = "restored through the backup API and verified"
        if backup_id is not None and conn.execute(
                "SELECT 1 FROM backups WHERE id=?", (backup_id,)).fetchone() is None:
            notes += ("; backup id %s was not in the copy" % backup_id)
            backup_id = None
        with ledger._Unit(conn):
            conn.execute(
                "INSERT INTO restore_drills(id, at, backup_id, outcome, notes) "
                "VALUES(?, ?, ?, 'passed', ?)",
                (drill_id, write_at, backup_id, notes))
            restored.append(conn, ifc.Event(
                event_id="restore_drill:%s:create:1" % drill_id,
                kind="restore", entity_type="restore_drill",
                entity_id=drill_id, at=ledger._clock(at),
                payload={"outcome": "passed", "backup_id": backup_id}), 0)
    finally:
        restored.close()
    return RestoreRecord(drill_id, backup_id, "passed",
                         "restored through the backup API and verified")


def prepare(path, at=None, backups_dir=None, backup_id=None):
    """Back the store up and settle its WAL; returns the backup record.

    The backup record is a row in the store, so it is written **before** a
    schema change measures the old file: this call is the last write the old
    release sees, which is what makes "the original is byte-identical" a fact
    about the change and not about the settle.
    """
    path = Path(path)
    store = ledger.Ledger.open(path)
    try:
        dest = Path(backups_dir or path.parent / "backups") / (
            path.stem + "-" + _stamp(at) + ".db")
        record = take(store, dest, at=at, backup_id=backup_id)
        store.connection().execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        store.close()
    return record


def change_schema(path, migrations=None, at=None, backups_dir=None,
                  backup_id=None, prepared=None):
    """Back up, migrate a copy, and leave the original alone whatever happens.

    `prepared` is the record `prepare` returned; without it this call prepares
    first. The hash comparison is taken after the settle and before the change,
    so a difference it reports is the change's, and a success or failure is
    reported as it is (`ChangeRecord.ok`).
    """
    path = Path(path)
    if not path.exists():
        raise schema.SchemaRefused("store_missing", path,
                                   "there is no store to change")
    record = prepared or prepare(path, at=at, backups_dir=backups_dir,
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
    conn.execute("PRAGMA foreign_keys=OFF")
    savepoint = "bvh_rebuild_%s" % uuid.uuid4().hex[:8]
    conn.execute("SAVEPOINT %s" % savepoint)
    try:
        for kind, name, _sql in objects:
            if kind == "trigger":
                conn.execute("DROP TRIGGER %s" % _quote(name))
            elif kind == "index" and not name.startswith("sqlite_"):
                conn.execute("DROP INDEX %s" % _quote(name))
        temporary_table = table + "_rebuild"
        conn.execute(table_sql.replace("CREATE TABLE %s" % table,
                                       "CREATE TABLE %s" % temporary_table, 1))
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
        conn.execute("ROLLBACK TO %s" % savepoint)
        conn.execute("RELEASE %s" % savepoint)
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=%d" % foreign_keys)
    return len(indexes) + len(triggers)


def _quote(name):
    return '"%s"' % name.replace('"', '""')
