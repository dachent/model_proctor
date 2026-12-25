#!/usr/bin/env python3
"""backups — the tick's own backup: due, taken, or named as refused (S7b).

The plan's rule (3.4, GOV-1) is an hourly backup of the ledger and the state
service on the same volume. `core/backup.take` already is that backup: the
SQLite backup API from one read snapshot, the copy opened and checked
(integrity, schema, chain, count and head), hashed, recorded beside itself, its
`backups` row written and its ledger event appended. What was missing is the
caller: no tick took one, so a store ran for ever with no backup anywhere and
nothing said so.

This module is the decision only — is one due, take it, and what happened —
kept out of `tick.py` so the interval and the refusal have one owner:

  * **due** when the store has no `backups` row, or when its newest readable
    `at` is at least `backup_interval_seconds` old (the default is the plan's
    hour);
  * **not due** inside the interval, and also when the newest stamp is in the
    future (`clock_ahead`): a store whose clock went back would otherwise take
    one backup per tick;
  * **taken** is `core/backup.take`'s own record — path, bytes, events, head —
    and the row it writes. The file names carry the tick's own stamp and a short
    id, so two ticks never meet at one destination;
  * **refused** is named with the take's own code and the tick goes on: a full
    disk or a folder that cannot be written must not stop dispatch, and it must
    not pass silently either.

Nothing is deleted here: `take` sweeps only its own `.tmp-` leftovers older than
a day, and the folder keeps every backup the interval produced.

Stdlib only, Python 3.10.
"""
import os
import sys
import uuid
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import backup  # noqa: E402
import clock  # noqa: E402
import host_log  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "Backups"
#: The plan's interval: one backup an hour (3.4).
DEFAULT_INTERVAL_SECONDS = 3600
ENTITY = "backup"
NAME = "control"
#: What the tick's report calls each answer.
TAKEN = "taken"
NOT_DUE = "not_due"
REFUSED = "refused"
NOT_CONFIGURED = "not_configured"


class BackupTickRefused(RuntimeError):
    """A backup decision that cannot be made at all."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def interval_of(config):
    """The interval in seconds, the plan's hour when the config names none.

    A value that is not a whole number of seconds, or not positive, is a refusal
    of the configuration rather than a guess: a backup that silently never runs
    is the fault this module exists to close.
    """
    value = (config or {}).get("backup_interval_seconds")
    if value is None:
        return DEFAULT_INTERVAL_SECONDS
    if isinstance(value, bool) or not isinstance(value, int):
        raise BackupTickRefused(
            "interval", ifc.REQUEST_INVALID,
            "backup_interval_seconds is a whole number of seconds, not %r"
            % (value,))
    if value <= 0:
        raise BackupTickRefused(
            "interval", ifc.REQUEST_INVALID,
            "backup_interval_seconds is positive (%r): a tick that backs up on "
            "every pass would fill the volume it is protecting" % (value,))
    return value


def folder_of(config, db):
    """Where the backups go: the config's folder, or `<db's folder>/backups`."""
    named = (config or {}).get("backups")
    if isinstance(named, str) and named.strip() and os.path.isabs(named):
        return Path(named)
    if named not in (None, ""):
        raise BackupTickRefused(
            "folder", ifc.ARGUMENT_MISSING,
            "backups is an absolute path, not %r" % (named,))
    return Path(db).parent / "backups"


def last(conn):
    """The newest recorded backup: its id, path and the stamp it was taken at."""
    row = conn.execute(
        "SELECT id, at, path FROM backups ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {"backup_id": row["id"], "at": row["at"] or "", "path": row["path"]}


def _age(now_text, earlier_text):
    """Seconds from `earlier_text` to `now_text`, or None when either is unreadable."""
    now = host_log.parse_time(now_text)
    then = host_log.parse_time(earlier_text)
    if now is None or then is None:
        return None
    return int((now - then).total_seconds())


def hour(store, conn, folder, interval, at=None, backup_id=None):
    """One tick's backup decision, taken when it is due; never raises for it."""
    stamp = clock.now(at)
    if interval is None:
        return {"state": NOT_CONFIGURED, "at": stamp,
                "why": "no backup interval is configured"}
    newest = last(conn)
    if newest is not None:
        age = _age(stamp, newest["at"])
        if age is not None and age < 0:
            return {"state": NOT_DUE, "at": stamp, "last_at": newest["at"],
                    "last": newest["backup_id"], "interval_seconds": interval,
                    "why": "clock_ahead"}
        if age is not None and age < interval:
            return {"state": NOT_DUE, "at": stamp, "last_at": newest["at"],
                    "last": newest["backup_id"], "age_seconds": age,
                    "interval_seconds": interval}
        # an unreadable stamp is due: a backup whose time cannot be read is no
        # evidence that one is not owed
    destination = Path(folder) / ("%s-%s-%s.db" % (
        NAME, stamp.replace(":", "").replace("-", ""),
        uuid.uuid4().hex[:6]))
    identifier = backup_id or ("backup-%s-%s" % (
        stamp.replace(":", "").replace("-", ""), uuid.uuid4().hex[:6]))
    try:
        record = backup.take(store, destination, at=stamp, backup_id=identifier)
    except Exception as exc:                              # noqa: BLE001 - named
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        return {"state": REFUSED, "at": stamp, "code": code,
                "detail": str(exc)[:400], "folder": str(folder),
                "interval_seconds": interval,
                "last_at": None if newest is None else newest["at"]}
    return {"state": TAKEN, "at": stamp, "backup_id": record.backup_id,
            "path": record.path, "bytes": int(record.bytes),
            "events": int(record.events), "head": record.head,
            "sha256": record.sha256, "interval_seconds": interval,
            "last_at": None if newest is None else newest["at"]}
