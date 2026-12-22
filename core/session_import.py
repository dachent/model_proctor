#!/usr/bin/env python3
"""session_import — the bootstrap session list on `control.db` (SES-1 R21).

The list is given by the caller (name and host session id), every id is read
back from the host through an injected reader, and each id that is missing or
wrong is named. A name is never a key: children of one parent share a name, so
the row's key is the host's session id. No real session id, host token or user
path belongs in this repository; the tests use invented ids.
"""
import sqlite3
import time

import interfaces as ifc

INTERFACE = "SessionImport"
NAME_PREFIX = ">> "


class ImportRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


def _now(at=None):
    return at or time.strftime("%Y-%m-%dT%H:%M:%S")


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise ImportRefused(call, ifc.ARGUMENT_MISSING, f"no {name}")
    return value


def split_name(name):
    """`>> s1/<lane>` -> ("s1", "<lane>"); a child keeps the prefix it has."""
    text = name[len(NAME_PREFIX):] if name.startswith(NAME_PREFIX) else name
    if "/" not in text:
        return (text or None), None
    sprint, lane = text.split("/", 1)
    return (sprint or None), (lane or None)


def import_bootstrap(conn, entries, reader, *, at=None):
    """Check each id against the host, write its row, name every miss.

    `reader(host_session_id)` is the host's own read: it returns a dict with
    at least `session_id`, or raises (or returns None) when the host does not
    have it. Nothing is written from the caller's list alone.
    """
    if not callable(reader):
        raise ImportRefused("import", ifc.ARGUMENT_MISSING,
                            "the host reader is not callable")
    stamp = _now(at)
    imported, missing, unreadable = [], [], []
    seen = set()
    for entry in entries or ():
        if not isinstance(entry, dict):
            raise ImportRefused("import", ifc.REQUEST_INVALID,
                               "a bootstrap entry is an object")
        name = _text(entry.get("name"), "import", "name")
        host_id = _text(entry.get("host_session_id"), "import",
                        "host_session_id")
        if host_id in seen:
            raise ImportRefused("import", ifc.REQUEST_ID_REUSED,
                               f"{host_id} is listed twice")
        seen.add(host_id)
        try:
            found = reader(host_id)
        except LookupError:
            missing.append({"host_session_id": host_id, "name": name,
                            "why": "the host does not have this session"})
            continue
        except Exception as exc:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": f"{type(exc).__name__}: {exc}"})
            continue
        if not isinstance(found, dict) or found.get("session_id") != host_id:
            missing.append({"host_session_id": host_id, "name": name,
                            "why": "the host does not have this session"})
            continue
        read_back = found.get("name") or found.get("title") or ""
        if read_back and read_back != name:
            missing.append({"host_session_id": host_id, "name": name,
                            "why": f"the host calls it {read_back!r}"})
            continue
        sprint, lane = split_name(name)
        try:
            conn.execute(
                "INSERT INTO sessions(sid, name, lane, sprint, "
                "host_instance_id, host_session_id, agent_id, parent_sid, "
                "lease_id, bootstrap_line, imported_at, read_back, state) "
                "VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, "
                "'imported')",
                (host_id, name, lane, sprint,
                 entry.get("host_instance_id"), host_id,
                 entry.get("bootstrap_line"), stamp,
                 read_back or "read_back"))
        except sqlite3.IntegrityError:
            raise ImportRefused("import", ifc.REQUEST_ID_REUSED,
                               f"{host_id} is already imported") from None
        imported.append({"sid": host_id, "name": name})
    return {"imported": imported, "missing": missing,
            "unreadable": unreadable, "at": stamp}
