#!/usr/bin/env python3
"""store_upgrade — the store a new release brings with it (LED-2#2).

A release of a later schema refuses a store of an earlier one (`open_control`
answers `upgrade_required`), and until now a new release over an older store
refused for ever. This module is the one place that carries that store across:

  1. **prepare** migrates a *copy* (`state_schema.upgrade_with_copy`, which is
     the old release's own "prepare": the original file is the rollback) and
     records it in `<gov>/store-switch.json`, naming both paths and versions;
  2. the new release's **first tick** reads that copy — through
     `<gov>/config.upgrade.json`, the owner's config with `db` pointing at the
     copy — so the store in force, `<state>/control.db`, is byte-identical the
     whole time the release is still unproven;
  3. **complete** runs only on the same completed tick that ends the release's
     standing switch: the old store is copied aside byte for byte
     (`control.db.pre-<version>`) and the migrated copy replaces it with one
     `os.replace`. **rollback** (a tick that did not complete) deletes the copy
     and the record: the old store was never written, so there is nothing to
     undo.

Every step is resumable: the record says what was started, and a kill anywhere
leaves one readable store and a release that matches it. A store that cannot be
read is refused by name, never treated as "nothing to migrate".

Stdlib only, Python 3.10.
"""
import json
import os
import shutil
from pathlib import Path

RECORD = "store-switch.json"
UPGRADE_CONFIG = "config.upgrade.json"
CONFIG_NAME = "config.json"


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


def record(root):
    """The standing record, or None; a record that cannot be read refuses."""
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


def _write(root, body):
    target = Path(root) / RECORD
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    os.replace(str(temporal), str(target))
    return body


def _drop(root):
    path = Path(root) / RECORD
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def prepare(root, store, revision=None, at=None):
    """Migrate a copy of an older `store`, or pick up the one already started.

    Answers None when there is nothing to carry (no store yet, or one this code
    can open); otherwise the plan: `{"copy": path, "from": v, "to": v,
    "switched": False}`, or `{"copy": None, ..., "switched": True}` when the
    replace has landed and only the record was not written.
    """
    store = Path(store)
    standing = record(root)
    found = version(store)
    target = target_version()
    if standing is not None:
        copy = Path(standing["to"])
        if standing.get("switched") is True:
            if found == target:
                return {"copy": None, "switched": True,
                        "from": standing.get("from_version"), "to": target}
            raise StoreRefused(
                "store_upgrade", "store_migration_incomplete",
                "%s says the switch to %s is done and %s is at version %r"
                % (Path(root) / RECORD, copy, store, found))
        if copy.is_file():
            if version(copy) == target:
                return {"copy": copy, "switched": False,
                        "from": standing.get("from_version"), "to": target}
            raise StoreRefused(
                "store_upgrade", "store_migration_incomplete",
                "the migrated copy %s is not at version %r" % (copy, target))
        if found == target:
            # the replace landed, the record was not written: finish it
            _write(root, dict(standing, switched=True))
            return {"copy": None, "switched": True,
                    "from": standing.get("from_version"), "to": target}
        raise StoreRefused(
            "store_upgrade", "store_migration_incomplete",
            "%s names a copy that is gone and %s is at version %r, not %r"
            % (Path(root) / RECORD, store, found, target))
    if found is None or found >= target:
        return None
    prepared, backup_path = _prepared(store, found)
    try:
        import backup as backup_module
        change = backup_module.change_schema(store, prepared=prepared)
    except Exception as exc:                                  # noqa: BLE001
        raise StoreRefused("store_upgrade", getattr(exc, "code", None)
                           or "migration_failed", str(exc)) from None
    if not change.ok:
        raise StoreRefused("store_upgrade", "migration_failed", change.error)
    _write(root, {"from": str(store), "to": change.new_path,
                  "from_version": change.version_from,
                  "to_version": change.version_to,
                  "backup": str(backup_path),
                  "revision": revision, "switched": False,
                  "at": at or _now()})
    return {"copy": Path(change.new_path), "switched": False,
            "from": change.version_from, "to": change.version_to}


def _prepared(store, found):
    """The old release's prepare, done for it: a byte copy and its hash (S3).

    `core/backup.py::prepare` takes the record itself and checks the store's
    integrity, chain and head — it opens the store, which this release's code
    cannot do to a store of an earlier schema. What is lost with the record
    taken here is exactly that: `backup_id`, `events`, `head` and
    `integrity_ok` (nothing was read inside the old store); the file is the
    rollback either way, byte for byte.
    """
    import backup as backup_module
    backup_path = store.with_name(store.name + ".pre-" + str(found))
    if not backup_path.is_file() or _digest(backup_path) != _digest(store):
        shutil.copy2(str(store), str(backup_path))
    digest = _digest(backup_path)
    return (backup_module.BackupRecord(
        backup_id="", path=str(backup_path), sha256=digest,
        bytes=backup_path.stat().st_size, integrity_ok=0,
        source=str(store.resolve())), backup_path)


def upgrade_config(root, copy):
    """`config.json` with `db` on the copy: the new release's tick reads this.

    The owner's own file is not touched: while the release is unproven, the
    store in force and the configuration that names it stay as they were.
    """
    source = Path(root) / CONFIG_NAME
    try:
        body = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StoreRefused("store_upgrade", "schema_refused",
                           "%s cannot be read (%s)" % (source,
                                                       type(exc).__name__)
                           ) from None
    if not isinstance(body, dict):
        raise StoreRefused("store_upgrade", "schema_refused",
                           "%s is not a configuration" % (source,))
    body["db"] = str(copy)
    target = Path(root) / UPGRADE_CONFIG
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    os.replace(str(temporal), str(target))
    return target


def drop_config(root):
    """The upgrade tick's configuration, once it has answered."""
    try:
        (Path(root) / UPGRADE_CONFIG).unlink()
    except FileNotFoundError:
        pass


def complete(root, store):
    """Switch the store to the migrated copy; the old one stays beside it."""
    store = Path(store)
    standing = record(root)
    if standing is None:
        return None
    if standing.get("switched") is True:
        drop_config(root)
        return standing
    copy = Path(standing["to"])
    if copy.is_file():
        _ensure(store.parent)
        os.replace(str(copy), str(store))
    _write(root, dict(standing, switched=True, at=_now()))
    drop_config(root)
    return record(root)


def rollback(root, store):
    """A tick that did not complete: the copy and the record go, the store stays."""
    standing = record(root)
    if standing is None:
        drop_config(root)
        return None
    if standing.get("switched") is True:
        return standing                  # already switched: not ours to undo
    for one in (standing.get("to"), standing.get("backup")):
        try:
            Path(one).unlink()
        except (TypeError, FileNotFoundError):
            pass
    _drop(root)
    drop_config(root)
    return {"switched": False, "rolled_back": True,
            "from": standing.get("from_version"), "to": standing.get("to_version"),
            "at": _now()}


def _ensure(folder):
    folder = Path(folder)
    if not folder.is_dir():
        folder.mkdir(parents=True, exist_ok=True)


def _digest(path):
    import hashlib
    digest = hashlib.sha256()
    with open(str(path), "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _now():
    import clock
    return clock.now()
