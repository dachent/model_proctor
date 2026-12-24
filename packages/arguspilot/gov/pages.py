#!/usr/bin/env python3
"""pages — the one way the governor pages you (4.3a item 2, STO-6, LED-4).

A page is a comment that mentions you on one fixed issue of the project's
tracker, and it is **delivered** only when it is read back by id. The page is an
outbound write, so it goes through the gate (`core/outbound_gate.py`): the
adapter this module writes through must be the gated tracker, and every write
carries its key (`bvh:<intent id>`) in the body, so a page that landed is found
again by its key after a crash and never posted twice.

Two calls, one path:

  * `page(...)` — the ledger can take the event: the write goes through
    `core/remote_writes.py` (an intent row, the write, a result row), the comment
    is read back by id, and the delivery is one `page` event;
  * `page_unrecorded(...)` — the store refused to open (a schema version this
    governor does not run), so no row can be written: the page is sent through
    the gated adapter, read back by id, and its delivery is spilled to one file
    under the state root. `drain(...)` records every spilled page in the ledger
    at the next tick that has a store of this version, by the same event id, so a
    repeated drain writes nothing twice.

The test of a page is the comment's id, not the adapter's word: a reply that
says "ok" with no comment behind it is `adapter_unknown`, and the page is not
counted as delivered.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import outbound_gate  # noqa: E402
import outbound_scan  # noqa: E402
import release  # noqa: E402
import remote_writes  # noqa: E402

INTERFACE = "Page"
SPILL_NAME = "pages.jsonl"
ENTITY = "page"
EVENT_ID = "page:%s:delivered"


class PageRefused(RuntimeError):
    """A page this module will not send, or one whose delivery is not shown."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Page(NamedTuple):
    """One page and what is known about its delivery."""

    key: str
    ticket: str
    state: str
    comment_id: str
    remote_id: str
    at: str
    recorded: bool

    def as_dict(self):
        return {"key": self.key, "ticket": self.ticket, "state": self.state,
                "comment_id": self.comment_id, "remote_id": self.remote_id,
                "at": self.at, "recorded": self.recorded}


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise PageRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
    return value


def _gated(adapter, call):
    """Only the gate's own tracker writes: a bare adapter is refused by name."""
    if adapter is None:
        raise PageRefused(call, ifc.ARGUMENT_MISSING,
                          "a page needs the project's tracker adapter")
    if not isinstance(adapter, outbound_gate.GatedTrackerAdapter):
        raise PageRefused(
            call, ifc.POLICY_REFUSED,
            "the adapter is not the gated tracker, so the page would leave "
            "without the outbound check (STO-6); wrap it with "
            "OutboundGate.gated_tracker")
    return adapter


def _event_id(key):
    return EVENT_ID % key


def _read_back(adapter, ticket, key, remote_id, call="page"):
    """The comment's id, read back from the ticket's own comment list."""
    if not remote_id:
        raise PageRefused(call, ifc.ADAPTER_UNKNOWN,
                          "the write reported no comment; a page without an id "
                          "is not delivered")
    try:
        comments = adapter.read_comments(ticket)
    except ifc.InterfaceRefused as exc:
        raise PageRefused(call, exc.code,
                          "the comment list cannot be read: %s"
                          % (exc.detail or exc.code)) from None
    for comment in comments or ():
        if getattr(comment, "comment_id", None) != remote_id:
            continue
        if key not in (getattr(comment, "body", "") or ""):
            raise PageRefused(
                call, ifc.ADAPTER_UNKNOWN,
                "comment %r is there without this page's key; a comment is "
                "delivered when it is this page" % (remote_id,))
        return str(remote_id)
    raise PageRefused(call, ifc.ADAPTER_UNKNOWN,
                      "comment %r is not in the ticket's list, so the page is "
                      "not read back" % (remote_id,))


def _lookup(adapter, key, call="page"):
    try:
        found = adapter.lookup_by_key(key)
    except ifc.InterfaceRefused as exc:
        raise PageRefused(call, exc.code,
                          "the key %r cannot be looked up: %s"
                          % (key, exc.detail or exc.code)) from None
    if found is None or getattr(found, "kind", None) not in ("comment",):
        raise PageRefused(call, ifc.ADAPTER_UNKNOWN,
                          "the key %r names no comment" % (key,))
    return found


def page(*, ticket_key, body, key, reason, adapter, writer, conn, store, at=None):
    """Send one page, read it back by id, record its delivery as a page event.

    `body` is the text without the key; `key` is the intent key
    (`bvh:<intent id>`) that goes into the comment and that a repeat is found by.
    A key already delivered returns the recorded delivery and sends nothing
    (LED-4: one object, one row).
    """
    ticket = _text(ticket_key, "page", "ticket_key")
    text = _text(body, "page", "body")
    key = _text(key, "page", "key")
    _text(reason, "page", "reason")
    adapter = _gated(adapter, "page")
    if writer is None or conn is None or store is None:
        raise PageRefused("page", ifc.ARGUMENT_MISSING,
                          "the recorded path needs the writer, the connection "
                          "and the ledger; use page_unrecorded without a store")
    stored = _recorded(conn, key)
    if stored is not None:
        return stored
    call = lambda tracked, intent_key: tracked.comment(
        ticket, remote_writes.body_with_key(text, intent_key), intent_key)
    try:
        outcome = writer.send(adapter, call, kind="page", target=ticket,
                              body=text, key=key)
    except remote_writes.RemoteWriteRefused as exc:
        raise PageRefused("page", exc.code, exc.detail) from None
    remote_id = getattr(getattr(outcome, "result", None), "remote_id", None)
    if getattr(outcome, "state", None) not in ("CONFIRMED", "LANDED", None):
        raise PageRefused(
            "page", ifc.ADAPTER_UNKNOWN,
            "the write is %r, not confirmed; the next tick settles it by its key"
            % (getattr(outcome, "state", None),))
    comment_id = _read_back(adapter, ticket, key, remote_id)
    found = _lookup(adapter, key)
    stamp = release_stamp(at)
    entry = {"key": key, "ticket": ticket, "comment_id": comment_id,
             "remote_id": str(getattr(found, "remote_id", remote_id)),
             "reason": reason, "body_hash": hashlib.sha256(
                 text.encode("utf-8", "surrogatepass")).hexdigest(), "at": stamp}
    _append(conn, store, entry, at=stamp)
    return Page(key, ticket, "delivered", comment_id, entry["remote_id"], stamp,
                True)


def page_unrecorded(*, ticket_key, body, key, reason, adapter, state_root,
                    policy=None, scanner=None, at=None):
    """A page when no store of this schema version can take its row.

    The store that would hold the intent row is the one that refused, so the
    page cannot pass the incident gate either (it reads the same store). It
    still passes the outbound **scan** (STO-6) and its key is still in the body;
    the comment is read back by id and the delivery is spilled under the state
    root for `drain` to record at the next tick with a store of this version.
    The entry says which check answered (`gate` or `scan`).
    """
    ticket = _text(ticket_key, "page_unrecorded", "ticket_key")
    text = _text(body, "page_unrecorded", "body")
    key = _text(key, "page_unrecorded", "key")
    _text(reason, "page_unrecorded", "reason")
    adapter, checked = _checked_writer(
        adapter, policy, scanner, remote_writes.body_with_key(text, key))
    root = _root(state_root, "page_unrecorded")
    stamp = release.utc_now(at)
    try:
        delivery = adapter.comment(ticket,
                                   remote_writes.body_with_key(text, key), key)
    except outbound_gate.OutboundGateRefused as exc:
        raise PageRefused("page_unrecorded", exc.code,
                          "the gate refused the page: %s" % exc.reason) from None
    except ifc.InterfaceRefused as exc:
        raise PageRefused("page_unrecorded", exc.code, exc.detail) from None
    except outbound_scan.OutboundRefused as exc:
        raise PageRefused("page_unrecorded", ifc.POLICY_REFUSED,
                          "the scan refused the page: %s" % exc.reason) from None
    remote_id = getattr(delivery, "remote_id", None)
    comment_id = _read_back(adapter, ticket, key, remote_id,
                            call="page_unrecorded")
    entry = {"key": key, "ticket": ticket, "comment_id": comment_id,
             "remote_id": str(remote_id), "reason": reason, "checked": checked,
             "body_hash": hashlib.sha256(
                 text.encode("utf-8", "surrogatepass")).hexdigest(), "at": stamp}
    spill(root, entry)
    return Page(key, ticket, "delivered", comment_id, str(remote_id), stamp,
                False)


def _checked_writer(adapter, policy, scanner, text):
    """(the writer to use, which check vouched for it).

    The gate when the adapter is the gate's own; otherwise the scan alone over
    the page's own text, and only when a policy is given — no policy is no scan,
    and an unwritten page.
    """
    if adapter is None:
        raise PageRefused("page_unrecorded", ifc.ARGUMENT_MISSING,
                          "a page needs the project's tracker adapter")
    if isinstance(adapter, outbound_gate.GatedTrackerAdapter):
        return adapter, "gate"
    if not callable(getattr(adapter, "comment", None)):
        raise PageRefused("page_unrecorded", ifc.ARGUMENT_MISSING,
                          "the adapter cannot comment")
    if policy is None:
        raise PageRefused(
            "page_unrecorded", ifc.POLICY_REFUSED,
            "the adapter is not the gated one and no data_policy was given, so "
            "no outbound check could run (STO-6)")
    outbound_scan.require_allowed("write", "tracker", body=text, policy=policy,
                                  scanner=scanner)
    return adapter, "scan"


def _append(conn, store, entry, at=None):
    """One page event; the same key twice is refused by the ledger itself."""
    event = ifc.Event(
        event_id=_event_id(entry["key"]), kind="page", entity_type=ENTITY,
        entity_id=entry["key"], at=release_stamp(at),
        payload={"ticket": entry["ticket"], "comment_id": entry["comment_id"],
                 "remote_id": entry["remote_id"], "reason": entry["reason"],
                 "body_hash": entry["body_hash"]})
    return store.append(conn, event, 0)


def _recorded(conn, key):
    """The delivery this key already has in the ledger, or None."""
    row = conn.execute("SELECT payload FROM events WHERE id=?",
                       (_event_id(key),)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        payload = {}
    return Page(key, payload.get("ticket", ""), "delivered",
                payload.get("comment_id", ""), payload.get("remote_id", ""),
                payload.get("at", ""), True)


def _root(state_root, call):
    if not isinstance(state_root, (str, os.PathLike)) or not str(state_root):
        raise PageRefused(call, ifc.ARGUMENT_MISSING, "no state root")
    root = os.path.abspath(str(state_root))
    return root


def spill_path(state_root):
    return Path(_root(state_root, "spill")) / SPILL_NAME


def spill(state_root, entry):
    """Append one delivery to the spilled file; a failure is named, never lost."""
    path = spill_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True) + "\n"
    try:
        with open(str(path), "a", encoding="utf-8") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise PageRefused("spill", ifc.SPOOL_UNREADABLE,
                          "%s cannot be written (%s)"
                          % (path, type(exc).__name__)) from None
    return str(path)


def spilled(state_root):
    """The entries the file holds; an unreadable line is named, never skipped."""
    path = spill_path(state_root)
    if not path.is_file():
        return [], []
    entries, unreadable = [], []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError) as exc:
        raise PageRefused("spilled", ifc.SPOOL_UNREADABLE,
                          "%s cannot be read (%s)"
                          % (path, type(exc).__name__)) from None
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            unreadable.append({"line": number, "why": "not JSON"})
            continue
        if not isinstance(entry, dict) or not entry.get("key"):
            unreadable.append({"line": number, "why": "no key"})
            continue
        entries.append(entry)
    return entries, unreadable


def drain(state_root, conn, store, at=None):
    """Record every spilled page in the ledger; return the names it recorded.

    A key already in the ledger writes nothing (the event id is the same), so a
    drain interrupted half-way runs again and finishes. The file is rewritten
    with what is left — entries the ledger would not take stay there, named.
    """
    path = spill_path(state_root)
    entries, unreadable = spilled(state_root)
    recorded, kept = [], []
    for entry in entries:
        if _recorded(conn, entry["key"]) is not None:
            recorded.append(entry["key"])
            continue
        try:
            _append(conn, store, entry, at=at or entry.get("at"))
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.DUPLICATE_EVENT:
                recorded.append(entry["key"])
                continue
            kept.append(entry)
            continue
        recorded.append(entry["key"])
    if path.is_file():
        try:
            with open(str(path), "w", encoding="utf-8") as stream:
                for entry in kept:
                    stream.write(json.dumps(entry, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise PageRefused("drain", ifc.SPOOL_UNREADABLE,
                              "%s cannot be rewritten (%s)"
                              % (path, type(exc).__name__)) from None
    return recorded, kept, unreadable


def release_stamp(at=None):
    """The one zoned-UTC spelling, so callers need one import for both modules."""
    return release.utc_now(at)
