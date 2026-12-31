#!/usr/bin/env python3
"""store_upgrade — the store a new release brings with it (LED-1 R24).

A release of a later schema refuses a store of an earlier one (`open_control`
answers `upgrade_required`). This module is the one place that carries that
store across, and the clause it holds is one order:

  1. **prepare** takes the old store's copy — SQLite's own backup when the
     store has committed pages in its `-wal`, the main file byte for byte when
     the WAL is empty — migrates a copy (`state_schema.upgrade_with_copy`) and
     records the plan in `<gov>/store-switch.json`: both paths, both versions,
     the release being installed, the release in force, and the old store's
     fingerprint (event count, chain head, main-file hash and WAL bytes);
  2. the new release's **first tick** reads a migrated copy through
     `<gov>/config.upgrade.json` and `<gov>/authorized.upgrade.json`; the store
     in force, the configuration in force and the authorized release in force
     are untouched;
  3. before the switch the old store is measured again against its fingerprint.
     A commit since the copy is `store_changed`: the copy and its record go, the
     old pair stays, and the next run starts over;
  4. the migrated copy's own `-wal` is checkpointed into it (the first tick's
     committed events live there), counted, and only then does **complete**
     move the old store aside as one trio (`control.db.pre-<v>` with its `-wal`
     and `-shm`) and put the copy in place. The same function that replaces the
     store writes the new `config.json`, `authorized.json` and `switch.json`,
     so the store and the release are one decision under one record;
  5. a kill at any step is resolved by `recover`, at the next install's start:
     a `switching` record is finished (the completed tick's store wins) or, if
     its copy cannot be read, the old trio is put back and the record dropped;
  6. the record closes (`switched: true`, `state: "closed"`) and a repeat
     install reads it as history, not as work to do — a later schema version
     (v4 to v5) and a second state root start a fresh upgrade.

Every public call answers with a `StoreRefused` (a name and a detail), never a
raw `OSError`/`sqlite3` error, and every file it writes is written under a
temporary name and renamed. Orphan copies and temporary files from a killed run
are swept before a fresh prepare.

Stdlib only, Python 3.10.
"""
import json
import os
import shutil
import sqlite3
import uuid
from pathlib import Path

RECORD = "store-switch.json"
UPGRADE_CONFIG = "config.upgrade.json"
UPGRADE_AUTHORIZED = "authorized.upgrade.json"
CONFIG_NAME = "config.json"
AUTHORIZED_NAME = "authorized.json"
SWITCH_NAME = "switch.json"

STATE_PREPARED = "prepared"
STATE_SWITCHING = "switching"
STATE_CLOSED = "closed"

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


def _state_of(body):
    state = body.get("state")
    if state in (STATE_PREPARED, STATE_SWITCHING, STATE_CLOSED):
        return state
    return STATE_CLOSED if body.get("switched") is True else STATE_PREPARED


def _read(root):
    """The record as it lies, closed ones included; a broken record refuses."""
    path = Path(root) / RECORD
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StoreRefused("store_upgrade", "schema_refused",
                           "%s cannot be read (%s)" % (path, type(exc).__name__)
                           ) from None
    if not isinstance(body, dict) or not isinstance(body.get("to"), str):
        raise StoreRefused("store_upgrade", "schema_refused",
                           "%s is not a store switch record" % (path,))
    return body


def record(root):
    """The live record (work owed), or None; a closed record is history."""
    body = _read(root)
    if body is None or _state_of(body) == STATE_CLOSED:
        return None
    return body


def _write(root, body):
    target = Path(root) / RECORD
    temporal = target.with_suffix(".json.tmp")
    try:
        temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        os.replace(str(temporal), str(target))
    except OSError as exc:
        _unlink(temporal)
        raise StoreRefused("store_upgrade", "write_failed",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    return body


def _drop(root):
    _unlink(Path(root) / RECORD)


def _write_json(path, body):
    """One JSON file, under a temporary name and a replace; a failure is named."""
    path = Path(path)
    temporal = path.with_suffix(path.suffix + ".tmp")
    try:
        temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        os.replace(str(temporal), str(path))
    except OSError as exc:
        _unlink(temporal)
        raise StoreRefused("store_upgrade", "write_failed",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    return path


def _unlink(path):
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _drop_trio(path):
    """Remove a store and its two sidecars, never following a link."""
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


def drop_config(root):
    """The upgrade tick's configuration, once it has answered."""
    _unlink(Path(root) / UPGRADE_CONFIG)


def drop_upgrade_authorized(root):
    """The probe release's own authorization, once the pair is decided."""
    _unlink(Path(root) / UPGRADE_AUTHORIZED)


def _pre_path(store, found):
    return Path(str(store) + ".pre-" + str(found))


def _version_or_none(path):
    try:
        return version(path)
    except StoreRefused:
        return None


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


def _file_digest(path):
    try:
        return _digest(path)
    except StoreRefused:
        return None


def _fingerprint(store):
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


def _count_head_conn(conn):
    try:
        count = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        row = conn.execute("SELECT chain_hash FROM events "
                           "ORDER BY seq DESC LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    return int(count), (row[0] if row is not None else EMPTY_HEAD)


# ---------------------------------------------------------------------------
# The copy, and the old store set aside
# ---------------------------------------------------------------------------

def _prepared(store, found, fingerprint):
    """The old release's prepare: the store as one readable file and its hash.

    A store whose `-wal` holds committed pages is copied with SQLite's own
    backup, so those pages are in the copy; a store with an empty WAL is copied
    byte for byte, which is exact and leaves `control.db.pre-<v>` a file the old
    release's own record named.
    """
    import backup as backup_module
    store = Path(store)
    backup_path = _pre_path(store, found)
    wal = Path(str(store) + "-wal")
    try:
        wal_bytes = wal.stat().st_size if wal.is_file() else 0
    except OSError as exc:
        raise StoreRefused("store_upgrade", "store_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    if wal_bytes:
        _backup(store, backup_path, fingerprint)
    else:
        if not backup_path.is_file() or _digest(backup_path) != _digest(store):
            temporal = backup_path.with_name(
                backup_path.name + ".tmp-" + uuid.uuid4().hex[:8])
            try:
                shutil.copy2(str(store), str(temporal))
                os.replace(str(temporal), str(backup_path))
            except OSError as exc:
                _unlink(temporal)
                raise StoreRefused("store_upgrade", "backup_failed",
                                   "%s: %s" % (type(exc).__name__, exc)
                                   ) from None
    for suffix in ("-wal", "-shm"):
        _unlink(Path(str(backup_path) + suffix))
    digest = _digest(backup_path)
    return (backup_module.BackupRecord(
        backup_id="", path=str(backup_path), sha256=digest,
        bytes=backup_path.stat().st_size, integrity_ok=0,
        source=str(store.resolve())), backup_path)


def _backup(store, backup_path, fingerprint):
    """SQLite's own backup of the store into `backup_path` (WAL included)."""
    temporal = backup_path.with_name(
        backup_path.name + ".tmp-" + uuid.uuid4().hex[:8])
    source, temporary = _readable(store)
    try:
        try:
            dest = sqlite3.connect(str(temporal), isolation_level=None)
            try:
                source.backup(dest)
            finally:
                dest.close()
        except (sqlite3.Error, OSError) as exc:
            raise StoreRefused("store_upgrade", "backup_failed",
                               "%s: %s" % (type(exc).__name__, exc)) from None
    finally:
        source.close()
        if temporary is not None:
            shutil.rmtree(str(temporary), ignore_errors=True)
    if (fingerprint["events"], fingerprint["head"]) != _count_head(temporal):
        got = _count_head(temporal)
        _unlink(temporal)
        raise StoreRefused(
            "store_upgrade", "store_changed",
            "the copy holds another snapshot than the store it was taken from: "
            "count %r/%r head %r/%r" % (
                got[0], fingerprint["events"], got[1], fingerprint["head"]))
    for suffix in ("-wal", "-shm"):
        _unlink(Path(str(temporal) + suffix))
    try:
        os.replace(str(temporal), str(backup_path))
    except OSError as exc:
        _unlink(temporal)
        raise StoreRefused("store_upgrade", "backup_failed",
                           "%s: %s" % (type(exc).__name__, exc)) from None


def prepare(root, store, revision=None, previous=None, at=None):
    """Migrate a copy of an older `store`, or pick up the one already started.

    Answers None when there is nothing to carry; otherwise the plan:
    `{"copy": path, "from": v, "to": v, "switched": False}`, or
    `{"copy": None, ..., "switched": True}` when the replace has landed and only
    the record was not written (the caller completes the pair).
    """
    store = Path(store)
    standing = record(root)
    found = version(store)
    target = target_version()
    if standing is not None:
        state = _state_of(standing)
        if state == STATE_SWITCHING:
            done = _finish_switch(root, standing, store,
                                  config=standing.get("config"), at=at)
            return {"copy": None, "switched": True,
                    "from": done.get("from_version"), "to": target}
        copy = Path(standing["to"])
        if copy.is_file():
            if version(copy) == target:
                return {"copy": copy, "switched": False,
                        "from": standing.get("from_version"), "to": target}
            raise StoreRefused(
                "store_upgrade", "store_migration_incomplete",
                "the migrated copy %s is not at version %r" % (copy, target))
        if found == target:
            # the replace landed, the record was not written: finish it
            return {"copy": None, "switched": True,
                    "from": standing.get("from_version"), "to": target}
        raise StoreRefused(
            "store_upgrade", "store_migration_incomplete",
            "%s names a copy that is gone and %s is at version %r, not %r"
            % (Path(root) / RECORD, store, found, target))
    _sweep(store, root)
    if found is None or found >= target:
        return None
    fingerprint = _fingerprint(store)
    prepared, backup_path = _prepared(store, found, fingerprint)
    try:
        import backup as backup_module
        change = backup_module.change_schema(store, prepared=prepared)
    except StoreRefused:
        _drop_trio(backup_path)
        raise
    except Exception as exc:                                  # noqa: BLE001
        _drop_trio(backup_path)
        raise StoreRefused("store_upgrade", getattr(exc, "code", None)
                           or "migration_failed", str(exc)) from None
    if not change.ok:
        _drop_trio(backup_path)
        if change.new_path and Path(change.new_path) != store:
            _drop_trio(Path(change.new_path))
        # a migration that ran while the old file moved under it is the same
        # fact as a changed fingerprint: the store changed since its copy
        code = ("store_changed" if change.error
                and "old file CHANGED" in change.error else "migration_failed")
        raise StoreRefused("store_upgrade", code, change.error)
    _write(root, {"from": str(store), "to": change.new_path,
                  "from_version": change.version_from,
                  "to_version": change.version_to,
                  "backup": str(backup_path),
                  "fingerprint": fingerprint,
                  "revision": revision, "previous": previous,
                  "state": STATE_PREPARED, "switched": False,
                  "at": at or _now()})
    return {"copy": Path(change.new_path), "switched": False,
            "from": change.version_from, "to": change.version_to}


def upgrade_config(root, copy, body=None, revision=None):
    """The configuration the new release's probe tick reads.

    `body` is the owner's configuration as the install will write it; the copy
    and the probe authorization are put in it here. The owner's own file, the
    store in force and the authorized release in force stay as they were.
    """
    if body is None:
        source = Path(root) / CONFIG_NAME
        try:
            body = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StoreRefused("store_upgrade", "schema_refused",
                               "%s cannot be read (%s)"
                               % (source, type(exc).__name__)) from None
    if not isinstance(body, dict):
        raise StoreRefused("store_upgrade", "schema_refused",
                           "%s is not a configuration" % (root,))
    body = dict(body)
    body["db"] = str(copy)
    try:
        for key in ("db", "spool", "state", "custody", "sessions"):
            Path(body[key]).parent.mkdir(parents=True, exist_ok=True)
            if key != "db":
                Path(body[key]).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StoreRefused("store_upgrade", "write_failed",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    if revision is not None:
        probe = _write_json(Path(root) / UPGRADE_AUTHORIZED,
                            {"revision": revision})
        body["authorized"] = str(probe)
    target = Path(root) / UPGRADE_CONFIG
    temporal = target.with_suffix(".json.tmp")
    try:
        temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        os.replace(str(temporal), str(target))
    except OSError as exc:
        _unlink(temporal)
        raise StoreRefused("store_upgrade", "write_failed",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    return target


def recover(root, store):
    """Resolve a record a kill left in the switch: finish it, or put old back."""
    standing = _read(root)
    if standing is None or _state_of(standing) != STATE_SWITCHING:
        return None
    store = Path(store)
    try:
        return _finish_switch(root, standing, store,
                              config=standing.get("config"))
    except StoreRefused as exc:
        if exc.code == "pair_incomplete":
            # the store is already the copy; the record stands for the next
            # start to write the pair — never undo a completed tick
            raise
        if _roll_back_switch(root, standing, store):
            raise StoreRefused(
                "store_upgrade", "copy_unreadable",
                "the migrated copy could not be finished; the old store is in "
                "force again and the next run starts the switch over") from None
        raise


def _roll_back_switch(root, standing, store):
    """Put the old trio back if the switch moved it; drop the record."""
    store = Path(store)
    backup = Path(standing.get("backup") or _pre_path(
        store, standing.get("from_version")))
    _restore(store, backup)
    left = _drop_trio(Path(standing["to"]))
    _drop(root)
    drop_config(root)
    drop_upgrade_authorized(root)
    if left:
        raise StoreRefused("store_upgrade", "cleanup_failed",
                           "the migrated copy could not be removed: %s"
                           % "; ".join(left))
    return _version_or_none(store) is not None


def complete(root, store, config=None, at=None):
    """Switch the store to the migrated copy and write the pair, or refuse.

    The old store is measured against the fingerprint `prepare` recorded; a
    commit since the copy refuses `store_changed` and the caller rolls back. The
    copy's WAL is checkpointed and counted before anything moves, and the old
    store is set aside as one trio before the copy is put in place.
    """
    store = Path(store)
    standing = _read(root)
    if standing is None:
        drop_config(root)
        drop_upgrade_authorized(root)
        return None
    state = _state_of(standing)
    if state == STATE_CLOSED:
        drop_config(root)
        drop_upgrade_authorized(root)
        return standing
    if state == STATE_SWITCHING:
        return _finish_switch(root, standing, store,
                              config=config or standing.get("config"), at=at)
    copy = Path(standing["to"])
    target = int(standing["to_version"])
    if not copy.is_file():
        if _version_or_none(store) == target:
            intent = dict(standing, state=STATE_SWITCHING, switched=False,
                          config=config if config is not None
                          else standing.get("config"))
            _begin_switch(root, intent)
            return _finish_switch(root, intent, store,
                                  config=config, at=at)
        raise StoreRefused(
            "store_upgrade", "store_migration_incomplete",
            "the record names %s, which is gone, and %s is at version %r"
            % (copy, store, _version_or_none(store)))
    now = _fingerprint(store)
    if standing.get("fingerprint") != now:
        raise StoreRefused(
            "store_upgrade", "store_changed",
            "the store changed since its copy (events/head/bytes %r/%r/%r/%r "
            "now %r/%r/%r/%r); the copy was thrown away and the old store is "
            "in force" % (
                (standing.get("fingerprint") or {}).get("events"),
                (standing.get("fingerprint") or {}).get("head"),
                (standing.get("fingerprint") or {}).get("sha256"),
                (standing.get("fingerprint") or {}).get("wal_sha256"),
                now.get("events"), now.get("head"), now.get("sha256"),
                now.get("wal_sha256")))
    events, head, digest = _settle_copy(copy)
    intent = dict(standing, state=STATE_SWITCHING, switched=False,
                  copy_sha256=digest, copy_events=events, copy_head=head,
                  config=config if config is not None else standing.get("config"),
                  at=at or _now())
    intent = _begin_switch(root, intent)
    return _finish_switch(root, intent, store, config=config, at=at)


def _begin_switch(root, intent):
    """The intent is durable before the first file moves."""
    return _write(root, intent)


def _settle_copy(copy):
    """Checkpoint the copy's WAL, verify it and answer (events, head, digest)."""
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
    busy, log, copied = (row or (1, 0, 0))
    if busy:
        raise StoreRefused(
            "store_upgrade", "store_busy",
            "the copy's WAL still has a reader: busy=%r frames=%r moved=%r"
            % (busy, log, copied))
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
        schema.verify(conn)
        schema.verify_schema(conn)
        reader = ledger.Ledger(conn=conn)
        reader.verify_chain(conn)
        events, head = reader.chain_head(conn)
    except StoreRefused:
        raise
    except Exception as exc:                                  # noqa: BLE001
        raise StoreRefused("store_upgrade", getattr(exc, "code", None)
                           or "store_unreadable", str(exc)) from None
    finally:
        conn.close()
    return int(events), head, _digest(copy)


def _set_aside(store, backup):
    """Move the old store to `backup`; a committed WAL takes both sidecars."""
    moved = []
    wal = Path(str(store) + "-wal")
    try:
        wal_bytes = wal.stat().st_size if wal.is_file() else 0
    except OSError:
        wal_bytes = 0
    for suffix in ("", "-wal", "-shm"):
        live = Path(str(store) + suffix)
        if not live.exists():
            continue
        if suffix in ("-wal", "-shm") and not wal_bytes:
            # an empty WAL and its index carry no page; they are not the store
            _unlink(live)
            continue
        destination = Path(str(backup) + suffix)
        try:
            os.replace(str(live), str(destination))
        except OSError as exc:
            for one in reversed(moved):
                try:
                    os.replace(str(Path(str(backup) + one)),
                               str(Path(str(store) + one)))
                except OSError:
                    pass
            raise StoreRefused(
                "store_upgrade", "switch_failed",
                "the old store could not be set aside at %s (%s: %s); what "
                "moved was put back" % (destination, type(exc).__name__, exc)
            ) from None
        moved.append(suffix)
    if not Path(store).exists() and not Path(backup).exists():
        raise StoreRefused("store_upgrade", "store_missing",
                           "neither %s nor its kept copy %s is there"
                           % (store, backup))
    return moved


def _place(store, copy):
    try:
        os.replace(str(copy), str(store))
    except OSError as exc:
        raise StoreRefused("store_upgrade", "switch_failed",
                           "%s could not be put at %s (%s: %s)"
                           % (copy, store, type(exc).__name__, exc)) from None


def _restore(store, backup, replace=True):
    """Put the kept copy back, main file and both sidecars."""
    store, backup = Path(store), Path(backup)
    restored = False
    for suffix in ("", "-wal", "-shm"):
        origin = Path(str(backup) + suffix)
        if not origin.exists():
            continue
        target = Path(str(store) + suffix)
        if target.exists() and not replace and suffix == "":
            continue
        try:
            os.replace(str(origin), str(target))
            restored = True
        except OSError:
            continue
    return restored


def _finish_switch(root, standing, store, config=None, at=None):
    """The one decision: store, configuration, authorization and record."""
    root, store = Path(root), Path(store)
    copy = Path(standing["to"])
    target = int(standing["to_version"])
    backup = Path(standing.get("backup") or _pre_path(
        store, standing.get("from_version")))
    events = standing.get("copy_events")
    head = standing.get("copy_head")
    try:
        if copy.is_file():
            _set_aside(store, backup)
            _place(store, copy)
        elif _version_or_none(store) != target:
            raise StoreRefused(
                "store_upgrade", "store_migration_incomplete",
                "the record names %s, which is gone, and %s is not at version "
                "%r" % (copy, store, target))
        got_events, got_head = _verified(store)
        if events is not None and (int(got_events) != int(events)
                                   or got_head != head):
            raise StoreRefused(
                "store_upgrade", "switch_failed",
                "the store at %s holds %r events at %r, the settled copy %r at "
                "%r" % (store, got_events, got_head, events, head))
    except StoreRefused:
        _restore(store, backup)
        _drop_trio(copy)
        _drop(root)
        drop_config(root)
        drop_upgrade_authorized(root)
        raise
    # the pair. A failure here leaves the switch record standing: the store is
    # already the copy and the next start's `recover` writes the pair again. A
    # governor that starts meanwhile reads a configuration and an authorization
    # that disagree (or an older store) and refuses by name — it never runs a
    # mismatched pair.
    try:
        body = config if config is not None else standing.get("config")
        if isinstance(body, dict) and body:
            _write_pair_config(root, body)
        revision = standing.get("revision")
        if revision:
            _write_pair_authorized(root, revision)
        _write_pair_switch(root, revision, standing.get("previous"), at=at)
        closed = _close_pair(root, standing, at=at)
    except StoreRefused as exc:
        raise StoreRefused(
            "store_upgrade", "pair_incomplete",
            "the store is at %s; the release pair could not be written (%s); "
            "the switch record stands and the next start writes it again"
            % (store, exc.detail)) from None
    drop_config(root)
    drop_upgrade_authorized(root)
    return closed


def _verified(store):
    """The store opens, its chain verifies, and its count and head answer."""
    schema = _schema()
    import ledger
    try:
        conn = schema.open_control(store, create=False)
    except Exception as exc:                                  # noqa: BLE001
        raise StoreRefused("store_upgrade", getattr(exc, "code", None)
                           or "store_unreadable", str(exc)) from None
    try:
        schema.verify(conn)
        schema.verify_schema(conn)
        reader = ledger.Ledger(conn=conn)
        reader.verify_chain(conn)
        return reader.chain_head(conn)
    finally:
        conn.close()


def _write_pair_config(root, body):
    return _write_json(Path(root) / CONFIG_NAME, body)


def _write_pair_authorized(root, revision):
    return _write_json(Path(root) / AUTHORIZED_NAME, {"revision": revision})


def _write_pair_switch(root, revision, previous, at=None):
    return _write_json(Path(root) / SWITCH_NAME,
                       {"revision": revision, "previous": previous,
                        "switched": True, "at": at or _now()})


def _close_pair(root, standing, at=None):
    closed = dict(standing, state=STATE_CLOSED, switched=True,
                  at=at or _now())
    closed.pop("config", None)
    return _write(root, closed)


def rollback(root, store):
    """A tick that did not complete: the copy and the record go, the store stays.

    A record already in the switch is a decision that was made (complete runs
    only on a completed tick): it is finished, never undone.
    """
    root, store = Path(root), Path(store)
    standing = _read(root)
    if standing is None:
        drop_config(root)
        drop_upgrade_authorized(root)
        return None
    state = _state_of(standing)
    if state == STATE_SWITCHING:
        return _finish_switch(root, standing, store,
                              config=standing.get("config"))
    if state == STATE_CLOSED:
        drop_config(root)
        drop_upgrade_authorized(root)
        return standing
    left = _drop_trio(Path(standing.get("to") or ""))
    backup = standing.get("backup")
    if backup:
        left += _drop_trio(Path(backup))
    _drop(root)
    drop_config(root)
    drop_upgrade_authorized(root)
    outcome = {"switched": False, "rolled_back": True,
               "from": standing.get("from_version"),
               "to": standing.get("to_version"), "at": _now()}
    if left:
        outcome["left"] = left
    return outcome


def _sweep(store, root):
    """Remove what a killed run left and no live record names (K-7)."""
    store, root = Path(store), Path(root)
    raw = _read(root)
    keep = set()
    if raw is not None:
        for key in ("to", "backup"):
            value = raw.get(key)
            if value:
                keep.add(os.path.normcase(str(Path(value))))
    for entry in list(store.parent.iterdir()):
        base = entry
        name = entry.name
        for suffix in ("-wal", "-shm", "-journal"):
            if name.endswith(suffix):
                base = Path(str(entry)[: -len(suffix)])
                break
        norm = os.path.normcase(str(base))
        an_upgrade_copy = base.name.startswith(store.stem + ".upgrade-")
        a_kept_copy = base.name.startswith(store.name + ".pre-")
        if (an_upgrade_copy or a_kept_copy) and norm not in keep:
            _drop_trio(base)
    for name in (RECORD + ".tmp", UPGRADE_CONFIG + ".tmp",
                 UPGRADE_AUTHORIZED + ".tmp", CONFIG_NAME + ".tmp",
                 AUTHORIZED_NAME + ".tmp", SWITCH_NAME + ".tmp"):
        _unlink(root / name)
    if raw is None:
        drop_config(root)
        drop_upgrade_authorized(root)


def _now():
    import clock
    return clock.now()
