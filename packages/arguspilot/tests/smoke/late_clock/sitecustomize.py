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
zero, nothing is patched and the process runs on the real clock. The next
`sitecustomize.py` on `sys.path` is executed too (the join's one chain), so a
proof run that also gives the process its room gets both effects.
"""
import datetime as _datetime
import os as _os
import sys as _sys

_HERE = _os.path.dirname(_os.path.abspath(__file__))


def _chain():
    """Execute the next `sitecustomize.py` on `sys.path`, once."""
    seen = False
    for entry in list(_sys.path):
        try:
            entry = _os.path.abspath(entry or ".")
        except (TypeError, ValueError):
            continue
        if not seen:
            if entry == _HERE:
                seen = True
            continue
        candidate = _os.path.join(entry, "sitecustomize.py")
        if _os.path.isfile(candidate) and candidate != __file__:
            try:
                with open(candidate, "rb") as stream:
                    code = compile(stream.read(), candidate, "exec")
                exec(code, {"__name__": "sitecustomize_next",
                            "__file__": candidate})
            except Exception:                  # noqa: BLE001 - a proof aid
                pass
            return


_chain()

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

    _REAL_TIME = _time_time = _sys.modules["time"].time

    def _shifted_time():
        return _REAL_TIME() + _OFFSET

    _sys.modules["time"].time = _shifted_time
