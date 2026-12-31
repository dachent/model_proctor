#!/usr/bin/env python3
"""session_bootstrap — the handover list, imported once by the tick (SES-1).

The source is one file, `<state>/bootstrap.json`: a list of
`{"name": ..., "host_session_id": ...}`, the list the prepared bootstrap script
writes at the handover (§4.5). The caller is the governor's own tick, where the
store and the host are live, and it runs **before** the sessions stage — so a
session the handover created is a row before anything reads the table.

The file is read and never written: it is evidence of what the handover made, not
state of the harness. An entry whose session the host does not know, or whose
name breaks the naming rule, is named and not imported; the others are, and the
import itself skips a row it already holds, so a second tick and a restart write
nothing twice (`session_import.import_bootstrap`).

An unreadable file is named and holds no other work: the refusal is this stage's
alone, the tick goes on, and the next tick reads the file again.

Stdlib only, Python 3.10.
"""
import json
from pathlib import Path

import interfaces as ifc

INTERFACE = "SessionBootstrap"
FILE = "bootstrap.json"


class BootstrapRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(detail or code)


def path_of(state):
    """The handover list's one path: the governor's state folder."""
    return Path(state) / FILE


def read(state):
    """The list as it stands; None when there is no file; anything else refuses."""
    path = path_of(state)
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BootstrapRefused("read", ifc.SCHEMA_REFUSED,
                               "%s cannot be read (%s); nothing was imported"
                               % (path, type(exc).__name__)) from None
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise BootstrapRefused("read", ifc.SCHEMA_REFUSED,
                               "%s is not JSON (%s); nothing was imported"
                               % (path, str(exc)[:200])) from None
    if not isinstance(body, list):
        raise BootstrapRefused("read", ifc.SCHEMA_REFUSED,
                               "%s is a %s, not a list of sessions; nothing was "
                               "imported" % (path, type(body).__name__))
    return body


def stage(governor, report, at=None):
    """The whole list, once, through the family's own session host."""
    path = path_of(governor.state)
    entries = read(governor.state)
    if entries is None:
        return {"state": "absent", "file": str(path)}
    adapter = getattr(getattr(governor, "adapters", None), "session_host", None)
    if adapter is None or not hasattr(adapter, "bootstrap"):
        raise BootstrapRefused("stage", ifc.ADAPTER_UNKNOWN,
                               "the %r family wires no session host to import "
                               "the handover list into"
                               % (getattr(governor.adapters, "family", "?"),))
    answer = adapter.bootstrap(entries)
    return dict(answer, state="imported", file=str(path))
