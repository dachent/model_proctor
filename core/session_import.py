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

import grant_register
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
    return at or grant_register.utc_now()


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise ImportRefused(call, ifc.ARGUMENT_MISSING, f"no {name}")
    return value


def split_name(name):
    """`>> >> s1/<lane>` -> ("s1", "<lane>"): every child prefix is stripped."""
    text = name
    while text.startswith(NAME_PREFIX):
        text = text[len(NAME_PREFIX):]
    if "/" not in text:
        return (text or None), None
    sprint, lane = text.split("/", 1)
    return (sprint or None), (lane or None)


def check_name(name):
    """The naming rule, one place: `>> ` and then `sprint/lane` (children add `>> `).

    Answers the reason a name is refused, or None. A name that does not carry
    the prefix (a lane's title is `">> "` plus its name, `session_host.title_for`)
    or that has no `sprint/lane` inside is not a lane's name: the caller names it
    and imports nothing for it.
    """
    if not isinstance(name, str) or not name.strip():
        return "no name"
    if not name.startswith(NAME_PREFIX):
        return "the name does not start with %r" % (NAME_PREFIX,)
    sprint, lane = split_name(name)
    if not sprint or not lane:
        return "the name is not %r plus `sprint/lane`" % (NAME_PREFIX,)
    return None


def import_bootstrap(conn, entries, reader, *, at=None):
    """Check the whole list first, then write it in one transaction (R11).

    `reader(host_session_id)` is the host's own read. A row already imported
    with the same data is reported and skipped, so repeating a list works; a
    host that gives no name is imported with read_back "name not checked".
    """
    if not callable(reader):
        raise ImportRefused("import", ifc.ARGUMENT_MISSING,
                            "the host reader is not callable")
    stamp = _now(at)
    checked, seen, unreadable = [], set(), []
    for entry in entries or ():
        if not isinstance(entry, dict):
            raise ImportRefused("import", ifc.REQUEST_INVALID,
                                "a bootstrap entry is an object")
        name = _text(entry.get("name"), "import", "name")
        host_id = _text(entry.get("host_session_id"), "import",
                        "host_session_id")
        if host_id in seen:
            raise ImportRefused("import", ifc.REQUEST_ID_REUSED,
                                f"{host_id} is listed twice; nothing was written")
        seen.add(host_id)
        try:
            found = reader(host_id)
        except LookupError:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": "the host does not have this session"})
            continue
        except Exception as exc:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": f"{type(exc).__name__}: {exc}"})
            continue
        if not isinstance(found, dict) or found.get("session_id") != host_id:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": "the host does not have this session"})
            continue
        read_back = found.get("name") or found.get("title") or ""
        if read_back and read_back != name:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": f"the host calls it {read_back!r}"})
            continue
        checked.append((entry, name, host_id, read_back))
    imported, skipped = [], []
    try:
        conn.execute("BEGIN IMMEDIATE")
        for entry, name, host_id, read_back in checked:
            row = conn.execute(
                "SELECT name, sprint, lane, bootstrap_line FROM sessions "
                "WHERE sid=?", (host_id,)).fetchone()
            if row is not None:
                same = (row["name"] == name
                        and row["bootstrap_line"] == entry.get("bootstrap_line"))
                if same:
                    skipped.append({"sid": host_id, "name": name})
                    continue
                raise ImportRefused(
                    "import", ifc.REQUEST_ID_REUSED,
                    f"{host_id} is already imported with other data")
            sprint, lane = split_name(name)
            conn.execute(
                "INSERT INTO sessions(sid, name, lane, sprint, "
                "host_instance_id, host_session_id, agent_id, parent_sid, "
                "lease_id, bootstrap_line, imported_at, read_back, state) "
                "VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, "
                "'imported')",
                (host_id, name, lane, sprint, entry.get("host_instance_id"),
                 host_id, entry.get("bootstrap_line"), stamp,
                 read_back or "name not checked"))
            imported.append({"sid": host_id, "name": name})
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return {"imported": imported, "skipped": skipped,
            "unreadable": unreadable, "at": stamp}
