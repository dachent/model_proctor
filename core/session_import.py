#!/usr/bin/env python3
"""session_import — the bootstrap session list on `control.db` (SES-1 R21).

The list is given by the caller (name and host session id), every id is read
back from the host through an injected reader, and each id that is missing or
wrong is named. A name is never a key: children of one parent share a name, so
the row's key is the host's session id. No real session id, host token or user
path belongs in this repository; the tests use invented ids.
"""
import os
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


def lane_of_title(title):
    """The lane a title was made for, and its parent's title (SES-1, O-6).

    The inverse of `session_host.title_for`: a lane's title is `">> "` plus
    `sprint/lane`, and a child's is one more `">> "` on its parent's title. A
    title the maker could not have made — no prefix, a blank part, whitespace, a
    control, a second slash, a dotted part — is refused here, in one place, so
    the check and the maker cannot drift apart. Answers `(lane, parent_title)`;
    raises `ValueError` with the reason.
    """
    if not isinstance(title, str) or not title.strip():
        raise ValueError("no name")
    text, depth = title, 0
    while text.startswith(NAME_PREFIX):
        text = text[len(NAME_PREFIX):]
        depth += 1
    if depth == 0:
        raise ValueError("the name does not start with %r" % (NAME_PREFIX,))
    if "/" not in text:
        raise ValueError("the name is not %r plus `sprint/lane`"
                         % (NAME_PREFIX,))
    sprint, lane = text.split("/", 1)
    if "/" in lane:
        raise ValueError("a lane name carries one `/`, not two")
    for part in (sprint, lane):
        if not part or part != part.strip():
            raise ValueError("a lane's two parts are not blank")
        if any(one.isspace() or not one.isprintable() for one in part):
            raise ValueError("a lane's parts hold no whitespace or controls")
        if "\\" in part or part in (".", ".."):
            raise ValueError("a lane's parts name no path")
    parent = title[len(NAME_PREFIX):] if depth > 1 else None
    return text, parent


def check_name(name):
    """The naming rule, one place: the reason a title is refused, or None.

    A title that `lane_of_title` cannot read back is not a lane's name: the
    caller names it and imports nothing for it.
    """
    try:
        lane_of_title(name)
    except ValueError as exc:
        return str(exc)
    return None


def canonical(path):
    """The one spelling of a folder, or None: links, short names, the prefix.

    `os.path.realpath` resolves an NTFS junction or symlink and an 8.3 short
    name on Windows. The extended `\\\\?\\` prefix is stripped first: Python
    reads `\\\\?\\C:\\x` as the relative `C:x`. A path that is not absolute has
    no spelling here — read against the governor's own cwd it would name a
    folder it does not know. The answer is case-folded for comparison.
    """
    if path is None:
        return None
    try:
        text = os.fspath(path)
    except TypeError:
        return None
    if isinstance(text, bytes):
        try:
            text = os.fsdecode(text)
        except (UnicodeError, ValueError):
            return None
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[len("\\\\?\\UNC\\"):]
    elif text.startswith("\\\\?\\"):
        text = text[len("\\\\?\\"):]
    if not os.path.isabs(text):
        return None
    try:
        real = os.path.realpath(text)
    except (OSError, ValueError):
        return None
    return os.path.normcase(real)


def within(cwd, roots):
    """Is the folder `cwd` one of `roots`, or below one? Both sides are real."""
    name = canonical(cwd)
    if name is None:
        return False
    for root in roots or ():
        base = canonical(root)
        if base is None:
            continue
        if name == base or name.startswith(base.rstrip("\\/") + os.sep):
            return True
    return False


def import_bootstrap(conn, entries, reader, *, at=None, writer=None):
    """Check the whole list first, then write it in one transaction (R11).

    `reader(host_session_id)` is the host's own read. A row already imported
    with the same data is reported and skipped, so repeating a list works; a
    host that gives no name is imported with read_back "name not checked".

    `writer(conn, entry, name, host_session_id, read_back)` is the caller's one
    row writer (SES-1's landed rows go through `session_host._write_row`, so the
    lane and the instance are the ones a start stores); without one this module
    writes its own row, for the direct caller.
    """
    if not callable(reader):
        raise ImportRefused("import", ifc.ARGUMENT_MISSING,
                            "the host reader is not callable")
    if writer is not None and not callable(writer):
        raise ImportRefused("import", ifc.ARGUMENT_MISSING,
                            "the row writer is not callable")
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
            if writer is not None:
                writer(conn, entry, name, host_id, read_back)
            else:
                sprint, lane = split_name(name)
                conn.execute(
                    "INSERT INTO sessions(sid, name, lane, sprint, "
                    "host_instance_id, host_session_id, agent_id, parent_sid, "
                    "lease_id, bootstrap_line, imported_at, read_back, state) "
                    "VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, "
                    "'imported')",
                    (host_id, name, lane, sprint,
                     entry.get("host_instance_id"), host_id,
                     entry.get("bootstrap_line"), stamp,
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
