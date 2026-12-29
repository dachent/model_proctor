#!/usr/bin/env python3
"""gov — the governor's package (S7a P1; P2's dispatch, caps, holds, targets).

The package is the one place a governor's code lives: `packages/arguspilot/gov/`
(ruling R-S2-4, which put it here in place of `core/gov/`). It holds no state of
its own: every write goes through the state service (`core/state_commands.py`,
`core/state_service.py`) and the ledger (`core/ledger.py`).

Importing this package is what makes the rest of it importable: the repository's
`core/` directory goes on `sys.path` (as every `core/` module expects) and this
directory goes beside it, so `import gov` then `gov.tick`, `gov.dispatch` works
and so does a flat `import release` inside the package. The submodules are
imported lazily (PEP 562), so a package's commit can add one without this file
being edited by another lane.

Stdlib only, Python 3.10.
"""
import importlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
#: `packages/arguspilot/gov` -> `packages/arguspilot` -> `packages` -> repo.
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")

for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

#: One tick's cadence (plan GOV-1; `core/state_service.py` reads the snapshot as
#: stale after two of them).
TICK_SECONDS = 30
#: The release folder's manifest and the file naming the authorized revision
#: (STO-1 R21/R22; S7a P6's installer writes both).
RELEASE_MANIFEST = "release-manifest.json"
AUTHORIZED_NAME = "authorized.json"
#: The page issue of the project's tracker is named by its target config; the
#: governor keeps none of its own.
PAGE_KIND = "page"

#: The seams other lanes of this wave fill, without editing this file: a
#: callable per named stage of a tick (`heartbeat` is P4's dead-man at the end of
#: a completed tick, `seats` is P5's verdict, `adapter` is P3's SessionHost).
HOOKS = {}

_PUBLIC = ("tick", "release", "pages", "dispatch", "caps", "hold_eval",
           "targets")


def register(name, call):
    """Add or replace one tick seam; a misnamed seam is refused loudly."""
    if name not in _SEAMS:
        raise KeyError("%r is not a tick seam; known: %s"
                       % (name, sorted(_SEAMS)))
    if call is not None and not callable(call):
        raise TypeError("a tick seam is a callable or None, not %r" % (call,))
    HOOKS[name] = call
    return call


def hook(name, default=None):
    """The registered seam, or `default` when the lane that owns it is absent."""
    if name not in _SEAMS:
        raise KeyError("%r is not a tick seam; known: %s"
                       % (name, sorted(_SEAMS)))
    return HOOKS.get(name, default)


_SEAMS = ("adapter", "seats", "plan", "heartbeat", "after_tick", "bar")


def __getattr__(name):
    if name in _PUBLIC:
        module = importlib.import_module("." + name, __name__)
        globals()[name] = module
        return module
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def __dir__():
    return sorted(list(globals()) + list(_PUBLIC))
