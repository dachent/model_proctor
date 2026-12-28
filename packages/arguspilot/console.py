#!/usr/bin/env python3
"""console — the one name to type: `arguspilot <verb>` and `runproctor doctor/status`.

OPS-1 writes the CLI as `arguspilot init/status/reconcile/next/doctor/pause/
resume/cancel/export-evidence` and, beside it, `runproctor doctor/status`. Both
are readers of the same `control.db` and both are `ops.py` already; what was
missing is the name. This module is the name and nothing else:

  * `arguspilot` runs every verb `ops.py` has (the operator's own commands);
  * `runproctor` runs exactly `doctor` and `status`, and refuses any other verb
    by name — a second name is a narrower door, never a second implementation.

The installer (`gov/install_release.py`) writes two `.cmd` shims beside the
release, each naming the release's own interpreter and this file, so on Windows
the name works without a launcher script:

  <gov>/bin/arguspilot.cmd  ->  "<release>/runtime/python.exe" .../console.py --as arguspilot %*
  <gov>/bin/runproctor.cmd  ->  "<release>/runtime/python.exe" .../console.py --as runproctor %*

`--as` is also read from the program name, so a shim may simply be a copy of the
other one renamed. Exit codes are `ops.py`'s: 0 read, 1 refused (and `doctor`
exits 1 when it is not clean).

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import os
import sys

# 54: a command run inside a project writes nothing into it — set before the
# first harness module is imported, or the import itself leaves __pycache__.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _path in (str(_HERE.parents[1] / "core"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ops  # noqa: E402

INTERFACE = "Console"
CONTROLS = ()
NAMES = ("arguspilot", "runproctor")
RUNPROCTOR_VERBS = ("doctor", "status")
EXIT_REFUSED = 1


def program(argv=None):
    """The name this call is made under: `--as` first, else the program name."""
    given = list(sys.argv if argv is None else argv)
    if given and given[0] == "--as":
        if len(given) < 2:
            return None, given[2:]
        return given[1], given[2:]
    return None, given


def dispatch(name, rest):
    """The verb list this name allows, or the refusal that names the verb."""
    if name not in NAMES:
        raise SystemExit(_refuse("name_unknown",
                                 "%r is not one of %s" % (name, list(NAMES))))
    if name == "arguspilot":
        return rest
    verb = rest[0] if rest else ""
    if verb not in RUNPROCTOR_VERBS:
        raise SystemExit(_refuse(
            "verb_not_offered",
            "runproctor offers %s only; %r is an arguspilot verb"
            % (list(RUNPROCTOR_VERBS), verb)))
    return rest


def _refuse(code, detail):
    import json
    print(json.dumps({"ok": False, "code": code, "detail": detail},
                     sort_keys=True))
    return EXIT_REFUSED


def main(argv=None):
    given = list(sys.argv[1:] if argv is None else argv)
    name, rest = program(given)
    if name is None:
        name = os.path.basename(sys.argv[0] or "")
        name = name[:-4] if name.lower().endswith(".exe") else name
        if name not in NAMES:
            name = "arguspilot"
    try:
        rest = dispatch(name, rest)
    except SystemExit as refused:
        return int(refused.code or EXIT_REFUSED)
    return ops.main(rest)


if __name__ == "__main__":
    sys.exit(main())
