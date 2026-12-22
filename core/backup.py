#!/usr/bin/env python3
"""backup — the hourly backup, the restore, and the schema change (LED-1, 3.4).

Three rules, each with a case that fails when it is broken:

  * **The backup is the SQLite backup API, never a file copy.** A `control.db` in
    WAL mode has committed rows in `-wal`; copying the main file alone loses
    them, and copying main plus `-wal` without the coordination the API gives
    takes a torn image. `take()` calls `Connection.backup` into a store the
    shipped open function created, then opens the copy through the same function
    and runs `PRAGMA integrity_check` and the object-by-object schema
    comparison. Only then is the `backups` row written, with the file's
    sha256 and size, so a later drill can prove it read the same bytes.
  * **A failed schema change leaves the old file and the old release.** R24: the
    change runs on a copy (`state_schema.upgrade_with_copy`), the original is
    byte-identical afterwards, and the copy is gone; the backup of the moment
    stays beside it. `change_schema()` compares the original's hash before and
    after and reports a difference rather than hiding it.
  * **A restore does not overwrite a live store without being told to.** The
    restore reads the backup through the shipped open (a corrupt backup refuses
    there, before anything is written), writes the target through the backup API
    again, then opens the result and verifies it; the `restore_drills` row
    records the outcome.

`rebuild_table()` is the recipe from `docs/steps/S2-P02.md` in code: a guarded
table cannot be rebuilt while its guard triggers are in place, so they are
lifted, the table is rebuilt, and they are put back from their stored SQL. The
proof that it worked is the schema comparison on the next open, which is what
the rebuild's caller gets for free.

Stdlib only, Python 3.10.
"""
import hashlib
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


class BackupRecord(NamedTuple):
    """One backup: what it is, where it is, and what it hashed to."""

    backup_id: str
    path: str
    sha256: str
    bytes: int
    integrity_ok: int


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


def take(store, dest, at=None, backup_id=None):
    """Copy the live store into `dest` through the backup API and record it."""
    dest = Path(dest)
    if not hasattr(store, "connection"):
        raise ifc.InterfaceRefused("backup", "take", ifc.ARGUMENT_MISSING,
                                   "a store with a connection is required")
    if dest.exists():
        raise schema.SchemaRefused("store_exists", dest,
                                   "the backup path already holds a file")
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = store.connection()
    created = schema.open_control(dest, create=True, at=at)
    try:
        source.backup(created)
    except sqlite3.Error as exc:
        created.close()
        raise schema.SchemaRefused("backup_failed", dest,
                                   f"{type(exc).__name__}: {exc}") from None
    finally:
        try:
            created.close()
        except sqlite3.Error:
            pass
    check = schema.open_control(dest, create=False)
    try:
        schema.verify(check)
    finally:
        check.close()
    backup_id = backup_id or "backup-" + uuid.uuid4().hex[:12]
    size = dest.stat().st_size
    digest = _sha256_file(dest)
    conn = store.connection()
    conn.execute("INSERT INTO backups(id, at, path, sha256, bytes, integrity_ok) "
                 "VALUES(?, ?, ?, ?, ?, 1)",
                 (backup_id, at or "", str(dest), digest, size))
    store.append(conn, ifc.Event(
        event_id=backup_id, kind="backup", entity_type="backup",
        entity_id=backup_id, at=at or "",
        sha256=digest, payload={"path": str(dest), "bytes": size}), 0)
    return BackupRecord(backup_id, str(dest), digest, size, 1)


def restore(backup_path, target, at=None, replace=False, backup_id=None,
            drill_id=None):
    """Write `backup_path` over `target` through the backup API, then verify it."""
    backup_path = Path(backup_path)
    target = Path(target)
    if not backup_path.exists():
        raise schema.SchemaRefused("store_missing", backup_path,
                                   "there is no backup at that path")
    if target.exists() and not replace:
        raise ifc.InterfaceRefused(
            "backup", "restore", ifc.SCHEMA_REFUSED,
            f"{target} already holds a file; replace=True is the caller's "
            "deliberate act")
    source = schema.open_control(backup_path, create=False)
    try:
        dest = (schema.open_control(target, create=False) if target.exists()
                else schema.open_control(target, create=True, at=at))
        try:
            source.backup(dest)
        except sqlite3.Error as exc:
            raise schema.SchemaRefused("restore_failed", target,
                                       f"{type(exc).__name__}: {exc}") from None
        finally:
            dest.close()
    finally:
        source.close()
    check = schema.open_control(target, create=False)
    try:
        schema.verify(check)
    finally:
        check.close()
    drill_id = drill_id or "drill-" + uuid.uuid4().hex[:12]
    restored = ledger.Ledger.open(target)
    try:
        conn = restored.connection()
        notes = "restored through the backup API and verified"
        # the backup was taken before its own row was written, so a caller's id
        # may not be in the copy: the note carries it and the row does not lie
        if backup_id is not None and conn.execute(
                "SELECT 1 FROM backups WHERE id=?", (backup_id,)).fetchone() is None:
            notes += ("; backup id %s was not in the copy" % backup_id)
            backup_id = None
        conn.execute(
            "INSERT INTO restore_drills(id, at, backup_id, outcome, notes) "
            "VALUES(?, ?, ?, 'passed', ?)",
            (drill_id, at or "", backup_id, notes))
        restored.append(conn, ifc.Event(
            event_id="restore-" + drill_id, kind="restore",
            entity_type="restore_drill", entity_id=drill_id, at=at or "",
            payload={"outcome": "passed", "backup_id": backup_id}), 0)
    finally:
        restored.close()
    return RestoreRecord(drill_id, backup_id, "passed",
                         "restored through the backup API and verified")


def change_schema(path, migrations=None, at=None, backups_dir=None,
                  backup_id=None):
    """Back up, migrate a copy, and leave the original alone whatever happens."""
    path = Path(path)
    if not path.exists():
        raise schema.SchemaRefused("store_missing", path,
                                   "there is no store to change")
    before = _sha256_file(path)
    version_from = schema.version_of(path)
    store = ledger.Ledger.open(path)
    try:
        dest = Path(backups_dir or path.parent / "backups") / (
            path.stem + "-" + _stamp(at) + ".db")
        record = take(store, dest, at=at, backup_id=backup_id)
    finally:
        store.close()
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
    return ChangeRecord(True, result.old_path, result.new_path,
                        result.version_from, result.version_to, record.path,
                        record.backup_id, "")


def rebuild_table(conn, table):
    """Rebuild one guarded table on `conn` and put its guards back.

    The recipe in `docs/steps/S2-P02.md`, and the reason it does not use
    `ALTER TABLE ... RENAME`: the guards are `BEFORE INSERT/UPDATE/DELETE`
    triggers, so they are lifted for the rebuild; and a rename either validates
    the *other* tables' triggers against a name that does not exist yet (with
    `legacy_alter_table` off) or leaves the table's own stored DDL naming the
    temporary table (with it on), which the schema comparison then refuses. So:
    create a copy under a temporary name, move the rows across, drop the table,
    create it again from its stored DDL, move the rows back, drop the temporary
    table, and restore the indexes and triggers from their stored SQL. The DDL
    text is therefore the same before and after, which is the point.

    Returns the number of indexes and triggers restored; the caller proves it by
    opening the store again (the schema comparison is the proof).
    """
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
    for kind, name, _sql in objects:
        if kind == "trigger":
            conn.execute("DROP TRIGGER %s" % _quote(name))
        elif kind == "index" and not name.startswith("sqlite_"):
            conn.execute("DROP INDEX %s" % _quote(name))
    temporary = table + "_rebuild"
    conn.execute(table_sql.replace("CREATE TABLE %s" % table,
                                   "CREATE TABLE %s" % temporary, 1))
    conn.execute("INSERT INTO %s SELECT * FROM %s"
                 % (_quote(temporary), _quote(table)))
    conn.execute("DROP TABLE %s" % _quote(table))
    conn.execute(table_sql)
    conn.execute("INSERT INTO %s SELECT * FROM %s"
                 % (_quote(table), _quote(temporary)))
    conn.execute("DROP TABLE %s" % _quote(temporary))
    for sql in indexes + triggers:
        conn.execute(sql)
    return len(indexes) + len(triggers)


def _quote(name):
    return '"%s"' % name.replace('"', '""')
