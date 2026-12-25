#!/usr/bin/env python3
"""sitecustomize — the smoke's clock step, for one governor process (S7b-1).

The case is "the machine clock an hour ahead and back between two ticks". The
machine's own clock is not changed (that is a global act and nothing a test may
do); what is stepped is the only clock the governor reads, in the process that
reads it. `gov/clock.py` formats `datetime.now(timezone.utc)` and the store's
lease times are epoch-based, so both are shifted by one value from the
environment:

    BVH_SMOKE_CLOCK_OFFSET_S=3600

The file is put on `PYTHONPATH` for that one process only. With no value, or
zero, nothing is patched and the process runs on the real clock.
"""
import datetime as _datetime
import os as _os
import time as _time

_OFFSET = float(_os.environ.get("BVH_SMOKE_CLOCK_OFFSET_S") or 0.0)

if _OFFSET:
    _REAL_DATETIME = _datetime.datetime
    _SHIFT = _datetime.timedelta(seconds=_OFFSET)

    class _Shifted(_REAL_DATETIME):
        """`datetime` with `now`/`utcnow` stepped; every other method is the base."""

        @classmethod
        def now(cls, tz=None):
            return _REAL_DATETIME.now(tz) + _SHIFT

        @classmethod
        def utcnow(cls):
            return _REAL_DATETIME.utcnow() + _SHIFT

    _datetime.datetime = _Shifted

    _REAL_TIME = _time.time

    def _shifted_time():
        return _REAL_TIME() + _OFFSET

    _time.time = _shifted_time
