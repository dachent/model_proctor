#!/usr/bin/env python3
"""store_upgrade — the store a new release brings with it (LED-1 R24).

A release of a later schema refuses a store of an earlier one (`open_control`
answers `upgrade_required`). This module makes the store the new release runs
on, and makes it a **new file beside the old one**:

  1. **prepare** takes the old store's copy — SQLite's own backup, so committed
     `-wal` pages are in it — into `<state>/control.v<schema>.db`, and migrates
     that copy in place. The old store is never opened for writing, moved,
     overwritten or deleted; its event count, chain head and bytes are taken
     first and are the fingerprint every later step re-checks;
  2. the new release's **first tick** reads that copy through
     `<state>/config.upgrade.json` and `<state>/authorized.upgrade.json`; the
     store in force, the configuration in force and the release in force are
     untouched. The copy's start takes a lock of its own (`lock_root`), so the
     installer keeps the state root's mutex from the first read to the switch;
  3. before the switch the old store is measured again against its fingerprint.
     A commit since the copy is `store_changed`: the copy and its probe files go,
     the old pair stays, and the next run starts over;
  4. the copy's own `-wal` is checkpointed into it, its schema and its chain are
     verified, and **one** `os.replace` of the release record writes the new
     release, its configuration and its store path together. The old store file
     is still there, byte for byte, under its own name;
  5. a kill anywhere before that replace leaves the old record in force and an
     unnamed copy, which the next run sweeps by its name; a kill after it leaves
     the new record in force. There is no switching state to finish.

Every public call answers with a `StoreRefused` (a name and a detail), never a
raw `OSError`/`sqlite3` error: a copy that cannot be read, a chain that does not
verify, a store that changed and a write that failed are each named (Y-6).

Stdlib only, Python 3.10.
"""
import json
import os
import shutil
import sqlite3
import uuid
from pathlib import Path

PROBE_CONFIG = "config.upgrade.json"
PROBE_AUTHORIZED = "authorized.upgrade.json"
#: AJ-1: the first tick on the copy is a rehearsal. Everything it writes lives
#: in this one folder beside the copy -- state, spool, ended, custody, sessions,
#: backups, snapshot, logs -- and the folder goes with the probe, whatever the
#: result. Its name is fixed so a killed rehearsal is swept by the next run.
REHEARSAL_DIR = "rehearsal"

EMPTY_HEAD = "0" * 64


class StoreRefused(RuntimeError):
    """A store this module will not carry across, with its reason by name."""

    def __init__(self, call, code, detail=None):
        self.call, self.code, self.detail = call, code, detail
        super().__init__(detail or code)


def _schema():
    import state_schema
    return state_schema


def target_version():
    """The schema version this code writes."""
    return max(m.version for m in _schema().CONTROL_MIGRATIONS)


def version(path):
    """The store's schema version, None when nothing is there; unreadable refuses."""
    try:
        return _schema().version_of(path)
    except Exception as exc:                                  # noqa: BLE001
        raise StoreRefused("store_upgrade", getattr(exc, "code", None)
                           or "store_unreadable", str(exc)) from None


def older(path):
    """True when `path` holds a store this code must migrate before it opens it."""
    found = version(path)
    return found is not None and found < target_version()


def copy_name(target=None):
    """The new store's own name: `control.v<schema>.db`, beside the old store."""
    return "control.v%d.db" % (target or target_version())


def copy_path(state_root, target=None):
    return Path(state_root) / copy_name(target)


def _same(one, other):
    import state_service
    return state_service.same_root(one, other)


def _unlink(path):
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _drop_trio(path):
    """Remove a store and its sidecars; never follows a link."""
    if path is None:
        return []
    left = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        member = Path(str(path) + suffix)
        try:
            if member.exists() or member.is_symlink():
                member.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            left.append("%s (%s)" % (member, type(exc).__name__))
    return left


def drop_probe(state_root):
    """The probe configuration, its authorization and the rehearsal's folder."""
    root = Path(state_root)
    for name in (PROBE_CONFIG, PROBE_AUTHORIZED):
        _unlink(root / name)
        _unlink(root / (name + ".tmp"))
    shutil.rmtree(str(root / REHEARSAL_DIR), ignore_errors=True)


def _digest(path):
    import hashlib
    digest = hashlib.sha256()
    try:
        with open(str(path), "rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s cannot be read (%s)"
                           % (path, type(exc).__name__)) from None
    return digest.hexdigest()


def _file_digest(path):
    try:
        return _digest(path)
    except StoreRefused:
        return None


def _count_head(path):
    """(events, chain head) read through plain SQL, for any schema version."""
    try:
        conn = sqlite3.connect(str(path), isolation_level=None)
    except sqlite3.Error as exc:
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    try:
        count = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        row = conn.execute("SELECT chain_hash FROM events "
                           "ORDER BY seq DESC LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    finally:
        conn.close()
    return int(count), (row[0] if row is not None else EMPTY_HEAD)


def _count_head_conn(conn):
    try:
        count = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        row = conn.execute("SELECT chain_hash FROM events "
                           "ORDER BY seq DESC LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    return int(count), (row[0] if row is not None else EMPTY_HEAD)


def _readable(store):
    """(connection, temporary folder) that can read the store and its WAL.

    A read-only URI open does not touch the file; when a leftover `-wal` cannot
    be read that way (its `-shm` is missing), the trio is copied beside a temp
    folder and that copy is opened, so the original is never opened for writing.
    """
    store = Path(store)
    conn = None
    try:
        conn = sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True,
                               isolation_level=None, timeout=1.0)
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn, None
    except sqlite3.DatabaseError:
        if conn is not None:
            conn.close()
    import tempfile
    temporary = Path(tempfile.mkdtemp(prefix="bvh-upgrade-"))
    copy = temporary / store.name
    try:
        shutil.copyfile(str(store), str(copy))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(store) + suffix)
            if sidecar.exists():
                shutil.copyfile(str(sidecar), str(Path(str(copy) + suffix)))
    except OSError as exc:
        shutil.rmtree(str(temporary), ignore_errors=True)
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s cannot be copied (%s)"
                           % (store, type(exc).__name__)) from None
    conn = sqlite3.connect(str(copy), isolation_level=None)
    return conn, temporary


def fingerprint(store):
    """The old store's own facts: count, head, main bytes and WAL bytes."""
    store = Path(store)
    conn, temporary = _readable(store)
    try:
        count, head = _count_head_conn(conn)
    finally:
        conn.close()
        if temporary is not None:
            shutil.rmtree(str(temporary), ignore_errors=True)
    wal = Path(str(store) + "-wal")
    try:
        wal_bytes = wal.stat().st_size if wal.is_file() else 0
    except OSError:
        wal_bytes = 0
    return {"events": count, "head": head, "sha256": _digest(store),
            "wal_sha256": _file_digest(wal) if wal_bytes else None,
            "wal_bytes": wal_bytes}


def sweep(state_root, store):
    """Remove what a killed run left under the names this one would write (K-7)."""
    import state_service
    state_root, store = Path(state_root), Path(store)
    path = copy_path(state_root)
    if not _same(path, store):
        _drop_trio(path)
    drop_probe(state_root)
    # the release record's own temporary: a kill between its write and its one
    # replace leaves it, and the next run's record write would meet it by name
    _unlink(state_root / (state_service.AUTHORIZED_NAME + ".tmp"))


def _backup_store(store, dest, want):
    """SQLite's own backup of the old store into `dest`, checked against `want`."""
    source, temporary = _readable(store)
    try:
        try:
            target = sqlite3.connect(str(dest), isolation_level=None)
            try:
                source.backup(target)
            finally:
                target.close()
        except (sqlite3.Error, OSError) as exc:
            raise StoreRefused("store_upgrade", "backup_failed",
                               "%s: %s" % (type(exc).__name__, exc)) from None
    finally:
        source.close()
        if temporary is not None:
            shutil.rmtree(str(temporary), ignore_errors=True)
    got = _count_head(dest)
    if (want["events"], want["head"]) != got:
        _drop_trio(dest)
        raise StoreRefused(
            "store_upgrade", "store_changed",
            "the copy holds another snapshot than the store it was taken from: "
            "count %r/%r head %r/%r"
            % (got[0], want["events"], got[1], want["head"]))
    for suffix in ("-wal", "-shm"):
        _unlink(Path(str(dest) + suffix))


def _migrate_copy(copy, target):
    """Bring the copy to this code's schema, in place; a failure drops it."""
    schema = _schema()
    try:
        conn = sqlite3.connect(str(copy), isolation_level=None)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        _drop_trio(copy)
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        schema.apply_migrations(conn, schema.CONTROL_MIGRATIONS)
        conn.execute("PRAGMA foreign_keys=ON")
        problems = list(conn.execute("PRAGMA foreign_key_check").fetchall())
        if problems:
            raise schema.SchemaRefused(
                "migration_failed", copy,
                "foreign key violations: %s" % (problems[:3],))
        schema.verify(conn)
        schema.verify_schema(conn)
    except Exception as exc:                                  # noqa: BLE001
        conn.close()
        _drop_trio(copy)
        code = getattr(exc, "code", None) or "migration_failed"
        raise StoreRefused("store_upgrade", code, str(exc)) from None
    conn.close()
    found = version(copy)
    if found != target:
        _drop_trio(copy)
        raise StoreRefused("store_upgrade", "migration_failed",
                           "the copy is at version %r, not %r"
                           % (found, target))


def prepare(state_root, store, at=None):
    """Copy the older `store` to its new name and migrate that copy.

    Answers None when there is nothing to carry; otherwise
    `{"copy": path, "from": v, "to": v, "fingerprint": {...}}`. A failure drops
    the copy and the probe files, and the old store is exactly as it was.
    """
    import clock
    store, state_root = Path(store), Path(state_root)
    found = version(store)
    target = target_version()
    if found is None or found >= target:
        return None
    path = copy_path(state_root, target)
    if _same(path, store):
        raise StoreRefused(
            "store_upgrade", "store_migration_incomplete",
            "the store in force is already named %s and is at version %r: the "
            "record and the file disagree" % (path, found))
    sweep(state_root, store)
    want = fingerprint(store)
    try:
        _backup_store(store, path, want)
        _migrate_copy(path, target)
    except StoreRefused:
        _drop_trio(path)
        drop_probe(state_root)
        raise
    return {"copy": str(path), "from": found, "to": target,
            "fingerprint": want, "at": at or clock.now()}


def _write_json(path, body):
    """One JSON file, under a temporary name and a replace; a failure is named."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporal = path.with_name(path.name + ".tmp")
    try:
        temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        os.replace(str(temporal), str(path))
    except OSError as exc:
        _unlink(temporal)
        raise StoreRefused("store_upgrade", "write_failed",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    return path


def upgrade_config(state_root, db, body, revision):
    """The configuration the new release's probe tick reads, beside the copy.

    `body` is the owner's configuration as the switch will write it; the store,
    the probe authorization and the private lock are put in it here. The
    configuration in force and the release in force stay as they were.

    AJ-1: the first tick on the copy is a **rehearsal**. Every path it writes
    through -- state (snapshot, ended, markers-aside, bootstrap), spool,
    custody, sessions and backups -- is the rehearsal's own folder beside the
    copy, and `rehearsal` is the one switch the governor asks at its two doors.
    The folder is removed with the probe, whatever the result; the next run's
    `sweep` removes one a kill left behind.
    """
    state_root, db = Path(state_root), Path(db)
    if not isinstance(body, dict):
        raise StoreRefused("store_upgrade", "schema_refused",
                           "%s is not a configuration" % (body,))
    body = dict(body)
    body["db"] = str(db)
    body["authorized"] = str(state_root / PROBE_AUTHORIZED)
    body["lock_root"] = str(db)
    private = state_root / REHEARSAL_DIR
    body["state"] = str(private)
    body["spool"] = str(private / "spool")
    body["custody"] = str(private / "custody")
    body["sessions"] = str(private / "sessions")
    body["backups"] = str(private / "backups")
    body["rehearsal"] = True
    try:
        for key in ("db", "spool", "state", "custody", "sessions", "backups"):
            Path(body[key]).parent.mkdir(parents=True, exist_ok=True)
            if key != "db":
                Path(body[key]).mkdir(parents=True, exist_ok=True)
        # the one record a governor reads before its adapters: copied in, so a
        # configuration accepted at init is accepted by the rehearsal too
        init_record = state_root / "init.json"
        if init_record.is_file():
            shutil.copyfile(str(init_record), str(private / "init.json"))
    except (KeyError, OSError) as exc:
        raise StoreRefused("store_upgrade", "write_failed",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    _write_json(state_root / PROBE_AUTHORIZED, {"revision": revision})
    return _write_json(state_root / PROBE_CONFIG, body)


def write_config(path, body):
    """The configuration in force, written under a temporary name and a replace."""
    return _write_json(path, body)


def settle_copy(copy):
    """Checkpoint the copy's WAL, verify its schema and chain, answer its facts.

    Every failure is a `StoreRefused`, the verification ones included: a bad
    chain or schema before the switch is a named refusal and the old store stays
    (Y-6), never a traceback out of the shipped command.
    """
    copy = Path(copy)
    try:
        conn = sqlite3.connect(str(copy), isolation_level=None)
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise StoreRefused("store_upgrade", "store_busy",
                           "the copy's WAL cannot be checkpointed (%s: %s)"
                           % (type(exc).__name__, exc)) from None
    busy, _log, _moved = (row or (1, 0, 0))
    if busy:
        raise StoreRefused(
            "store_upgrade", "store_busy",
            "the copy's WAL still has a reader: busy=%r" % (busy,))
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(copy) + suffix)
        if sidecar.exists():
            if suffix == "-wal" and sidecar.stat().st_size:
                raise StoreRefused(
                    "store_upgrade", "store_busy",
                    "%s still holds %d bytes after the checkpoint"
                    % (sidecar, sidecar.stat().st_size))
            _unlink(sidecar)
    schema = _schema()
    import ledger
    try:
        conn = schema.open_control(copy, create=False)
    except Exception as exc:                                  # noqa: BLE001
        raise StoreRefused("store_upgrade", getattr(exc, "code", None)
                           or "store_unreadable", str(exc)) from None
    try:
        try:
            schema.verify(conn)
            schema.verify_schema(conn)
            reader = ledger.Ledger(conn=conn)
            reader.verify_chain(conn)
            events, head = reader.chain_head(conn)
        except StoreRefused:
            raise
        except Exception as exc:                              # noqa: BLE001
            raise StoreRefused("store_upgrade", getattr(exc, "code", None)
                               or "store_unreadable", str(exc)) from None
    finally:
        conn.close()
    return int(events), head, _digest(copy)


def rollback(state_root, copy=None, store=None):
    """A tick that did not complete (or a changed store): the copy and probe go.

    The old store was never written, so it is identical, not restored, and the
    release record in force still names it.
    """
    state_root = Path(state_root)
    left = []
    if copy is not None and (store is None or not _same(copy, store)):
        left.extend(_drop_trio(Path(copy)))
    drop_probe(state_root)
    outcome = {"switched": False, "rolled_back": True}
    if left:
        outcome["left"] = left
    return outcome
