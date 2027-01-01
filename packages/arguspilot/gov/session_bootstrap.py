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
folder of this governor's workspace: the checkout, or one of that repository's
own worktrees (git's list of them). A bad entry is named and stops only itself.
The row itself is written by the session host's one row writer, so the lane is
the full `sprint/lane` and the instance is the host read back now.

The file is read and never written: it is evidence of what the handover made, not
state of the harness.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import subprocess
from pathlib import Path

import interfaces as ifc

INTERFACE = "SessionBootstrap"
FILE = "bootstrap.json"
#: The store's own record of the one act: an event per takeover, keyed once.
TAKEOVER_ENTITY = "bootstrap"
TAKEOVER_ID = "bootstrap.json"
NAME_PREFIX = ">> "
#: One git reading of the checkout's worktrees; a hang is not a takeover.
GIT_LIMIT_S = 60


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


def _worktrees(checkout):
    """This repository's own worktrees, from git's list of the checkout."""
    try:
        done = subprocess.run(
            ["git", "-C", checkout, "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=GIT_LIMIT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BootstrapRefused(
            "stage", ifc.ADAPTER_UNKNOWN,
            "the checkout's worktrees cannot be read (%s); nothing was taken"
            % (type(exc).__name__,)) from None
    if done.returncode != 0:
        raise BootstrapRefused(
            "stage", ifc.ADAPTER_UNKNOWN,
            "the checkout's worktrees cannot be read (git exit %d); nothing "
            "was taken" % (done.returncode,))
    return [line[len("worktree "):] for line in done.stdout.splitlines()
            if line.startswith("worktree ")]


def _workspace(governor):
    """The governor's own workspace: its checkout and that repository's own
    worktrees. Without a checkout the configured worktree root is all it has."""
    checkout = getattr(governor, "checkout", None)
    if isinstance(checkout, str) and checkout.strip():
        return tuple([checkout] + _worktrees(checkout))
    import paths
    return (str(paths.get("wt")),)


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
    store = governor.store()
    conn = store.connection()
    if entries is None:
        taken = _taken(conn)
        if taken is None:
            return {"state": "absent", "file": str(path)}
        return dict(_closed(conn, taken), state="closed", file=str(path))
    adapter = getattr(getattr(governor, "adapters", None), "session_host", None)
    if adapter is None or not hasattr(adapter, "bootstrap"):
        raise BootstrapRefused("stage", ifc.ADAPTER_UNKNOWN,
                               "the %r family wires no session host to import "
                               "the handover list into"
                               % (getattr(governor.adapters, "family", "?"),))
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
    answer = adapter.bootstrap(entries, roots=_workspace(governor))
    merged = dict(answer, state="imported", file=str(path), digest=digest)
    _record(governor, digest, merged, at or report.at)
    _named_in(report, merged)
    return merged
