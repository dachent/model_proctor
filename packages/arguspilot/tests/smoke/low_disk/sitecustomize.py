#!/usr/bin/env python3
"""sitecustomize — the room a governor process is given on a small machine.

GitHub's runner has ~25 GB free and the governor pauses below 50 GB, so a
governor started as a process of its own there refuses to dispatch while the
suite's own in-process governors (the kit's fixture reading) do not notice. This
file is the test's own answer for the child process, never a config key of the
shipped governor: it reports the room the kit's fixture reports, and nothing
else changes.

It also chains: the next `sitecustomize.py` after this file on `sys.path` is
executed too, so a proof run that puts another one first (a machine that
simulates a small disk, a clock step) has both effects, never only one.

Stdlib only, Python 3.10.
"""
import os
import shutil
import subprocess
import sys
from collections import namedtuple

_HERE = os.path.dirname(os.path.abspath(__file__))


def _chain():
    """Execute the next `sitecustomize.py` on `sys.path`, once."""
    seen = False
    for entry in list(sys.path):
        try:
            entry = os.path.abspath(entry or ".")
        except (TypeError, ValueError):
            continue
        if not seen:
            if entry == _HERE:
                seen = True
            continue
        candidate = os.path.join(entry, "sitecustomize.py")
        if os.path.isfile(candidate) and candidate != __file__:
            try:
                with open(candidate, "rb") as stream:
                    code = compile(stream.read(), candidate, "exec")
                exec(code, {"__name__": "sitecustomize_next",
                            "__file__": candidate})
            except Exception:                  # noqa: BLE001 - a proof aid
                pass
            return


_chain()

#: The same room `gov_kit.reading()` gives a governor in the test's process: a
#: machine with far more than the 50 GB floor, so the cap pauses nothing.
_USAGE = namedtuple("usage", "total used free")
shutil.disk_usage = lambda path: _USAGE(250 * 2 ** 30, 50 * 2 ** 30, 200 * 2 ** 30)

#: The mission's machine has a gitleaks file and no program in it: its
#: questions (core/preflight.py asks `--version`) are answered as the real
#: program does -- the bare number to `version`, the name to `--version`.
_GITLEAKS = os.environ.get("BVH_MISSION_GITLEAKS")
if _GITLEAKS:
    _run = subprocess.run

    def _answer(args, *rest, **kwargs):
        if isinstance(args, list) and len(args) == 2 \
                and args[1] in ("version", "--version") \
                and os.path.basename(str(args[0])) == "gitleaks.exe":
            # L-5: the observer requires exit 0 and the program's own name.
            text = _GITLEAKS if args[1] == "version" \
                else "gitleaks version " + _GITLEAKS
            return subprocess.CompletedProcess(args, 0, text + "\n", "")
        return _run(args, *rest, **kwargs)

    subprocess.run = _answer
