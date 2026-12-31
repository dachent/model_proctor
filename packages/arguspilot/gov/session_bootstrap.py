#!/usr/bin/env python3
"""session_bootstrap — the handover list, taken over once by the tick (SES-1).

The source is one file, `<state>/bootstrap.json`: a list of
`{"name": ..., "host_session_id": ...}`, the list the prepared bootstrap script
writes at the handover (§4.5). The caller is the governor's own tick, where the
store and the host are live, and it runs **before** dispatch — so a session the
handover created is a row before anything reads the table.

**The takeover is one act.** The first tick that finds the file takes it over,
records the file's digest with the result in the store (`bootstrap` events), and
is then closed; every later tick compares the digest and, when the file changed,
names it and imports nothing. The act is not taken at all — and the next tick
tries again — when the file cannot be read, when the host cannot be read, or
when the store holds a restore that was not accepted.

**Only a session of this workspace is taken.** Its own title must be the entry's
name exactly (a title-less session is not taken), and the host must show it in a
folder of this governor's workspace: the checkout, or the worktree root the
lane folders live under. A bad entry is named and stops only itself. The row
itself is written by the session host's one row writer, so the lane is the full
`sprint/lane` and the instance is the host read back now.

The file is read and never written: it is evidence of what the handover made, not
state of the harness.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
from pathlib import Path

import interfaces as ifc

INTERFACE = "SessionBootstrap"
FILE = "bootstrap.json"
#: The store's own record of the one act: an event per takeover, keyed once.
TAKEOVER_ENTITY = "bootstrap"
TAKEOVER_ID = "bootstrap.json"
NAME_PREFIX = ">> "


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
    """`(list, sha256 of its bytes)`; `(None, None)` when there is no file.

    A folder (or anything else that is not a file) at the path is a refusal,
    not "absent": the script put something there, and calling it absent would
    import nothing for ever. The bytes are decoded as UTF-8 with an optional
    BOM (`utf-8-sig`): a file PowerShell wrote is still a file of JSON.
    """
    path = path_of(state)
    if not path.exists():
        return None, None
    if not path.is_file():
        raise BootstrapRefused("read", ifc.SCHEMA_REFUSED,
                               "%s is not a file (a %s); nothing was imported"
                               % (path, "folder" if path.is_dir()
                                  else "special file"))
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BootstrapRefused("read", ifc.SCHEMA_REFUSED,
                               "%s cannot be read (%s); nothing was imported"
                               % (path, type(exc).__name__)) from None
    digest = hashlib.sha256(raw).hexdigest()
    try:
        body = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError) as exc:
        raise BootstrapRefused("read", ifc.SCHEMA_REFUSED,
                               "%s is not JSON (%s); nothing was imported"
                               % (path, str(exc)[:200])) from None
    if not isinstance(body, list):
        raise BootstrapRefused("read", ifc.SCHEMA_REFUSED,
                               "%s is a %s, not a list of sessions; nothing was "
                               "imported" % (path, type(body).__name__))
    return body, digest


def _within(cwd, roots):
    """Is the host's folder one of this workspace's folders, or below one?"""
    name = os.path.normcase(os.path.abspath(str(cwd)))
    for root in roots:
        base = os.path.normcase(os.path.abspath(str(root)))
        if name == base or name.startswith(base + os.sep):
            return True
    return False


def _workspace(governor):
    """The governor's own workspace: its checkout, and the worktree root."""
    roots = []
    checkout = getattr(governor, "checkout", None)
    if isinstance(checkout, str) and checkout.strip():
        roots.append(checkout)
    import paths
    roots.append(str(paths.get("wt")))
    return tuple(roots)


def _taken(conn):
    """The one takeover's record, or None; a record that cannot be read refuses."""
    try:
        row = conn.execute(
            "SELECT at, payload FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq DESC LIMIT 1",
            (TAKEOVER_ENTITY, TAKEOVER_ID)).fetchone()
    except Exception as exc:                    # noqa: BLE001 - unreadable store
        raise BootstrapRefused("takeover", getattr(exc, "code", None)
                               or ifc.SCHEMA_REFUSED,
                               "the takeover record cannot be read (%s); "
                               "nothing was imported"
                               % (type(exc).__name__,)) from None
    if row is None:
        return None
    try:
        body = json.loads(row["payload"] or "{}")
    except ValueError:
        body = None
    if not isinstance(body, dict) or not body.get("digest"):
        raise BootstrapRefused("takeover", ifc.SCHEMA_REFUSED,
                               "the takeover record's payload cannot be read; "
                               "nothing was imported")
    body.setdefault("at", row["at"])
    return body


def _closed(conn, taken):
    """The closed answer: the same act's rows, nothing imported this tick."""
    rows = {row["sid"]: row for row in
            conn.execute("SELECT sid, name FROM sessions").fetchall()}
    skipped = [{"sid": one["sid"], "name": one["name"]}
               for one in (list(taken.get("imported") or [])
                           + list(taken.get("skipped") or []))
               if isinstance(one, dict) and one.get("sid") in rows]
    return {"state": "closed", "digest": taken.get("digest"),
            "at": taken.get("at"), "instance": taken.get("instance"),
            "imported": [], "skipped": skipped, "rejected": [],
            "unreadable": [], "named": []}


def _record(governor, digest, answer, at):
    """The one act's record: the file's digest and what the act did."""
    store = governor.store()
    conn = store.connection()
    event = ifc.Event(
        event_id="bootstrap:%s:takeover:1" % digest[:16], kind="import",
        entity_type=TAKEOVER_ENTITY, entity_id=TAKEOVER_ID, at=at,
        actor="governor",
        payload={"digest": digest, "file": FILE,
                 "instance": answer.get("instance"),
                 "imported": list(answer.get("imported") or []),
                 "skipped": list(answer.get("skipped") or []),
                 "rejected": list(answer.get("rejected") or []),
                 "unreadable": list(answer.get("unreadable") or [])})
    try:
        with store.unit(conn):
            revision = store.current_revision(conn, TAKEOVER_ENTITY,
                                              TAKEOVER_ID)
            store.append(conn, event, revision)
    except Exception as exc:                    # noqa: BLE001 - unreadable store
        raise BootstrapRefused("takeover", getattr(exc, "code", None)
                               or ifc.SCHEMA_REFUSED,
                               "the takeover could not be recorded (%s); the "
                               "rows it wrote stand and the next tick reads the "
                               "file again" % (type(exc).__name__,)) from None


def _checked(entries, adapter, roots, conn):
    """Each entry, alone: `(good, rejected, unreadable)`, never all-or-nothing.

    A name the maker could not have made, a missing or repeated id and a line
    number that is not a whole number never reach the host. A session the host
    does not have, a title that is not the name (and no title at all), and a
    folder outside this workspace are named and not taken. A host that cannot
    be read at all is a refusal of the act, not a bad entry.
    """
    import session_import
    good, rejected, unreadable, seen = [], [], [], set()
    for entry in entries or ():
        if not isinstance(entry, dict):
            rejected.append({"name": None, "host_session_id": None,
                             "why": "an entry is an object, not %r"
                                    % (type(entry).__name__,)})
            continue
        name = entry.get("name")
        try:
            session_import.lane_of_title(name)
        except ValueError as exc:
            rejected.append({"name": name,
                             "host_session_id": entry.get("host_session_id"),
                             "why": str(exc)})
            continue
        host_id = entry.get("host_session_id")
        if not (isinstance(host_id, str) and host_id.strip()):
            rejected.append({"name": name, "host_session_id": host_id,
                             "why": "no host_session_id"})
            continue
        if host_id in seen:
            rejected.append({"name": name, "host_session_id": host_id,
                             "why": "the id is listed twice; nothing was "
                                    "written for this line"})
            continue
        seen.add(host_id)
        line = entry.get("bootstrap_line")
        if line is not None and (isinstance(line, bool)
                                 or not isinstance(line, int)):
            rejected.append({"name": name, "host_session_id": host_id,
                             "why": "bootstrap_line is a line number, not %r"
                                    % (line,)})
            continue
        row = conn.execute(
            "SELECT name, bootstrap_line FROM sessions WHERE sid=?",
            (host_id,)).fetchone()
        if row is not None and not (row["name"] == name
                                    and row["bootstrap_line"] == line):
            rejected.append({"name": name, "host_session_id": host_id,
                             "why": f"{host_id} is already imported with "
                                    f"other data"})
            continue
        try:
            one = adapter.session(host_id)
        except Exception as exc:                # noqa: BLE001 - the host's answer
            if getattr(exc, "code", None) == ifc.KEY_LOOKUP_MISSING:
                unreadable.append({"host_session_id": host_id, "name": name,
                                   "why": "the host does not have this "
                                          "session"})
                continue
            raise BootstrapRefused(
                "stage", getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                "the host could not be read for %s (%s); nothing was taken"
                % (host_id, type(exc).__name__)) from None
        if not one.title:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": "the host gives it no title; a session "
                                      "is taken only by its own title"})
            continue
        if one.title != name:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": f"the host calls it {one.title!r}"})
            continue
        cwd = getattr(one, "cwd", None)
        if not cwd:
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": "the host names no folder for it; a "
                                      "session outside this workspace is not "
                                      "taken"})
            continue
        if not _within(cwd, roots):
            unreadable.append({"host_session_id": host_id, "name": name,
                               "why": "the host shows it in %r, not this "
                                      "workspace" % (str(cwd)[:120],)})
            continue
        good.append(entry)
    return good, rejected, unreadable


def _named_in(report, answer):
    """The reconciliation and the refusals reach the tick's own list (O-7)."""
    for one in answer.get("rejected") or []:
        report.named.append({
            "call": "bootstrap", "code": ifc.REQUEST_INVALID,
            "detail": "bootstrap: %s is not imported: %s"
                      % (one.get("name") or one.get("host_session_id"),
                         one.get("why"))})
    for one in answer.get("unreadable") or []:
        report.named.append({
            "call": "bootstrap", "code": ifc.ADAPTER_UNKNOWN,
            "detail": "bootstrap: %s (%s) is not imported: %s"
                      % (one.get("name"), one.get("host_session_id"),
                         one.get("why"))})
    for one in answer.get("named") or []:
        report.named.append({
            "call": "bootstrap", "code": ifc.ADAPTER_UNKNOWN,
            "detail": "bootstrap: session %s (%s) is %s"
                      % (one.get("name"), one.get("session_id"),
                         one.get("where"))})


def stage(governor, report, at=None):
    """The whole list once: read, check, import, record; then closed."""
    import resume
    path = path_of(governor.state)
    entries, digest = read(governor.state)
    if entries is None:
        return {"state": "absent", "file": str(path)}
    adapter = getattr(getattr(governor, "adapters", None), "session_host", None)
    if adapter is None or not hasattr(adapter, "bootstrap"):
        raise BootstrapRefused("stage", ifc.ADAPTER_UNKNOWN,
                               "the %r family wires no session host to import "
                               "the handover list into"
                               % (getattr(governor.adapters, "family", "?"),))
    store = governor.store()
    conn = store.connection()
    try:
        unaccepted = resume.unaccepted_restore(conn)
    except Exception as exc:                    # noqa: BLE001 - unreadable marker
        raise BootstrapRefused("stage", getattr(exc, "code", None)
                               or ifc.SCHEMA_REFUSED,
                               "the restore marker cannot be read (%s); "
                               "nothing was taken" % (type(exc).__name__,)) \
            from None
    if unaccepted is not None:
        raise BootstrapRefused(
            "stage", ifc.CHECK_REFUSED,
            "the store was restored (drill %s) and the restore is not "
            "accepted; nothing was taken" % (unaccepted,))
    taken = _taken(conn)
    if taken is not None:
        if taken.get("digest") != digest:
            raise BootstrapRefused(
                "takeover", ifc.REQUEST_ID_REUSED,
                "the handover file was taken over at %s with digest %s; this "
                "file is another one (%s); nothing was imported"
                % (taken.get("at"), str(taken.get("digest"))[:16],
                   digest[:16]))
        return dict(_closed(conn, taken), state="closed", file=str(path))
    good, rejected, unreadable = _checked(entries, adapter, _workspace(governor),
                                          conn)
    answer = adapter.bootstrap(good)
    merged = dict(answer, state="imported", file=str(path), digest=digest,
                  rejected=rejected + list(answer.get("rejected") or []),
                  unreadable=unreadable + list(answer.get("unreadable") or []))
    _record(governor, digest, merged, at or report.at)
    _named_in(report, merged)
    return merged
