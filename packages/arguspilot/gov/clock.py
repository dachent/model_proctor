#!/usr/bin/env python3
"""clock — the governor's one time: read once, written in the stores' form (B1).

`core/lease_store.py` and `core/cap_meter.py` accept one spelling — UTC with a
`Z` — and refuse the rest; the register wants UTC without an offset; `owner_input`
and `owner_count` read either. One form serves all of them, so there is **one**
place in `gov/` that formats a time: here. A caller passes a datetime, a stored
time or nothing, and gets the same shape back.

Nothing else in `gov/` may call `strftime`, format a time by hand or keep a
clock of its own: a governor with two spellings of "now" refuses its own work,
which is exactly the fault this module closes.

Stdlib only, Python 3.10.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import host_log  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "Clock"
#: The stores' one spelling (`lease_store.TIME_FORMAT`, `cap_meter.TIME_FORMAT`).
UTC = "%Y-%m-%dT%H:%M:%SZ"


class ClockRefused(RuntimeError):
    """A time this module will not read."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__("clock refused (%s): %s" % (code, detail or ""))


def now(at=None):
    """The current time as the stores write it, or `at` read into the same form."""
    if at is None:
        return datetime.now(timezone.utc).strftime(UTC)
    if isinstance(at, datetime):
        moment = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime(UTC)
    if not isinstance(at, str) or not at.strip():
        raise ClockRefused(ifc.ARGUMENT_MISSING, "a time is a string")
    parsed = host_log.parse_time(at.strip())
    if parsed is None:
        raise ClockRefused(ifc.REQUEST_INVALID,
                           "the time %r cannot be read (write %s)" % (at, UTC))
    return parsed.astimezone(timezone.utc).strftime(UTC)


def after(stamp, seconds):
    """`stamp` plus `seconds` in the one stored form — a due time on a row.

    A retry's wait is written into the ledger as this value, so the governor
    that waits is never the only one that knows how long it waits.
    """
    base = datetime.strptime(now(stamp), UTC).replace(tzinfo=timezone.utc)
    return (base + timedelta(seconds=float(seconds or 0))).strftime(UTC)


def epoch(stamp):
    """A stored time as seconds since the epoch, or None when it cannot be read.

    The one place a stored stamp becomes a number again: a comparison between a
    host's millisecond timestamp and the governor's own time goes through it.
    """
    try:
        base = datetime.strptime(now(stamp), UTC).replace(tzinfo=timezone.utc)
    except ClockRefused:
        return None
    return base.timestamp()


def plain(at=None):
    """The same moment in the register's spelling (UTC, no offset).

    One conversion at one boundary, for `core/grant_register.py`, which accepts
    nothing else (`hold_eval` calls this; nothing else may).
    """
    return now(at)[:-1]


class Clock:
    """A clock a caller can hold: `clock()` for now, `clock(at)` to normalise."""

    def __init__(self, at=None):
        self.at = at

    def __call__(self, at=None):
        return now(self.at if at is None else at)

    def set(self, at):
        self.at = at
        return self

# written into the release by the probe
