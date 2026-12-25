#!/usr/bin/env python3
"""wal — the write-ahead log against a ceiling fixed in the config (S7b).

A `control.db` in WAL mode keeps committed pages in its `-wal` file until a
checkpoint can reset it, and SQLite's own automatic checkpoint is a *page
count*, not a bound: a reader that holds a read transaction pins the frames
behind it, so a store written for a day against one held reader grows without
limit. Nothing in the governor read that file before this module, so nothing
could say how large the log had become and nothing paged.

The rule here is one number the configuration fixes before the run
(`wal_ceiling_bytes`) and one decision a tick makes from it:

  * **under** the ceiling: nothing is done. SQLite's own checkpoint keeps
    ordinary operation small, and cutting the log on every tick would be a write
    amplifier of its own;
  * **over** it: one passive checkpoint. A passive checkpoint never blocks and
    never invokes a busy handler, so it cannot stall the tick on a reader. If it
    copied every frame, nothing pins the log and `TRUNCATE` — which may block, so
    it is only reached when the passive pass proved the log free — resets the
    file. The word then is `under` again, with `cut` naming how;
  * **held**: the passive pass could not copy the frames because a reader holds
    a snapshot older than them. The tick says so, names the size, and pages
    once. A process the governor did not start is not its to end (GOV-4: never
    by image name or command line), so ending the reader is the owner's act and
    the page carries the reading; the next tick after the reader ends truncates
    the log and the condition closes.

The subject of the page is the ceiling alone — no size, no count, no path — so
every tick over the same ceiling is the same condition and one page. The size
travels in the record, where it changes.

Stdlib only, Python 3.10.
"""
import os
import sys
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "Wal"
CONFIG_KEY = "wal_ceiling_bytes"
UNDER = "under"
HELD = "held"
OVER = "over"
NOT_CONFIGURED = "not_configured"
REFUSED = "refused"
#: The page's code and its one text (no path, no count, no free form).
PAGE_CODE = "wal_over_ceiling"
PAGE_TEXT = ("The governor's write-ahead log is above the ceiling its "
             "configuration sets and a reader is holding it open, so it cannot "
             "be cut. End that reader; the next tick truncates the log and this "
             "condition closes.")


class WalRefused(RuntimeError):
    """A ceiling that cannot be read or applied."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def ceiling_of(config):
    """The ceiling in bytes, or None when the configuration names none."""
    value = (config or {}).get(CONFIG_KEY)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise WalRefused("ceiling", ifc.REQUEST_INVALID,
                         "%s is a whole number of bytes, not %r"
                         % (CONFIG_KEY, value))
    if value <= 0:
        raise WalRefused("ceiling", ifc.REQUEST_INVALID,
                         "%s is positive (%r)" % (CONFIG_KEY, value))
    return value


def path_of(db_path):
    return Path(str(db_path) + "-wal")


def size_of(db_path):
    """The `-wal` file's size in bytes; 0 when the store has none."""
    try:
        return path_of(db_path).stat().st_size
    except OSError:
        return 0


def check(store, ceiling, *, at=None):
    """One tick's ceiling decision, from the log as the store holds it now."""
    if ceiling is None:
        return {"state": NOT_CONFIGURED, "bytes": None, "ceiling": None}
    conn = store.connection()
    db_path = _database_path(conn) or store.path
    before = size_of(db_path)
    body = {"state": UNDER, "bytes": before, "ceiling": ceiling,
            "cut": None, "checkpoint": None}
    if before <= ceiling:
        return body
    try:
        passive = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except Exception as exc:                              # noqa: BLE001 - named
        return dict(body, state=REFUSED,
                    code=getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                    detail="the passive checkpoint failed: %s: %s"
                           % (type(exc).__name__, str(exc)[:200]))
    busy, log, copied = (int(passive[0]), int(passive[1]), int(passive[2])) \
        if passive is not None else (0, 0, 0)
    body["checkpoint"] = {"busy": busy, "frames": log, "copied": copied}
    after = size_of(db_path)
    body["bytes"] = after
    if after <= ceiling:
        body["cut"] = "passive"
        return body
    if log > copied:
        # a reader holds the frames: TRUNCATE would block the tick for as long
        # as that reader lives, so it is not attempted
        return dict(body, state=HELD)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except Exception as exc:                              # noqa: BLE001 - named
        return dict(body, state=REFUSED,
                    code=getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                    detail="the truncate failed: %s: %s"
                           % (type(exc).__name__, str(exc)[:200]))
    final = size_of(db_path)
    body["bytes"] = final
    if final <= ceiling:
        body["cut"] = "truncate"
        return body
    return dict(body, state=OVER)


def _database_path(conn):
    """The file behind `main` on this connection, or None for a memory store."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:                                     # noqa: BLE001 - named
        return None
    for row in rows:
        if row[1] == "main" and row[2]:
            return row[2]
    return None
