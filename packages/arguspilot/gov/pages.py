#!/usr/bin/env python3
"""pages — one page per condition, and never a second one for it (B2-B4, B10).

A page is a comment that mentions the owner on the project's page issue. The
rules this module holds:

  * **one object per condition.** The key is a digest of the whole condition —
    the refusal code and the store's identity, or the release revision and every
    file's digest — plus the condition's occurrence number. Before anything is
    posted the key is looked up in the ledger **and** in the spill file, so a
    governor restarted for ever still posts one page; when the condition clears
    and comes back, its occurrence number moves and the page is new;
  * **no path, no exception's text, no command line in a body.** The text is a
    constant per condition plus the code from the closed list and the facts the
    condition names — a session's id, its activity, the number of queued
    prompts, a process's pid — never a failure's own sentence, a stack text, a
    path or a command line; a body that could grow with what stands is capped and
    counts what it left out (`gov/upkeep.py`).
  * **the store that cannot be read has its own path.** The page for a store of
    another schema version goes through the *raw* tracker and the outbound scan
    (the incident gate reads that store, so it cannot answer); it is the one
    named exception to the gate, and `tick.py` keeps the raw adapter private to
    it. Every other page goes through the gate;
  * **a spilled line is never lost.** `drain` records what it can and rewrites
    the file through a temporary file and `os.replace`; a line it cannot read is
    moved aside under its own name and named in the answer.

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

import clock  # noqa: E402
import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import outbound_gate  # noqa: E402
import outbound_scan  # noqa: E402
import remote_writes  # noqa: E402

INTERFACE = "Page"
SPILL_NAME = "pages.jsonl"
ASIDE_NAME = "pages-aside"
CONDITION_ENTITY = "page_condition"
PAGE_ENTITY = "page"
KEY_PREFIX = "bvh:page:"
#: The one body of the unreadable-store page: a constant, plus the code.
UNREADABLE_TEXT = ("The governor cannot read its own store and has stopped. "
                   "Dispatch stays stopped until a store of this schema version "
                   "is in place.")


class PageRefused(RuntimeError):
    """A page this module will not send, or one whose delivery is not shown."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Page(NamedTuple):
    key: str
    ticket: str
    state: str
    comment_id: str
    remote_id: str
    at: str
    recorded: bool
    occurrence: int = 0

    def as_dict(self):
        return {"key": self.key, "ticket": self.ticket, "state": self.state,
                "comment_id": self.comment_id, "remote_id": self.remote_id,
                "at": self.at, "recorded": self.recorded,
                "occurrence": self.occurrence}


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise PageRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
    return value


def digest_of(parts):
    """The digest of a whole condition: an ordered list of (name, value) pairs."""
    if not isinstance(parts, (list, tuple)) or not parts:
        raise PageRefused("digest_of", ifc.ARGUMENT_MISSING,
                          "a condition is a list of (name, value) pairs")
    rows = []
    for one in parts:
        if not isinstance(one, (list, tuple)) or len(one) != 2:
            raise PageRefused("digest_of", ifc.REQUEST_INVALID,
                              "a condition part is (name, value)")
        rows.append([str(one[0]), one[1]])
    material = json.dumps(rows, sort_keys=True, ensure_ascii=True,
                          separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


def key_for(code, digest, occurrence=1):
    """The page’s key: the kind, the condition’s digest, and its occurrence (W7, K1).

    The key is the **condition** — the kind plus its stable subject and cause —
    and the occurrence it stands at. The first occurrence keeps the old key; a
    condition that closes and comes back is another occurrence, so it carries
    its number and is a new page (K1: the tracker's own look-up would otherwise
    answer with the first page for ever). A condition whose subject moved
    (another revision, another lane) is another digest and a new page. No hour,
    no count of ticks, no path and no error text is in the key.
    """
    _text(code, "key_for", "code")
    _text(digest, "key_for", "digest")
    base = "%s%s:%s" % (KEY_PREFIX, code, digest[:16])
    if occurrence in (None, 1, "1"):
        return base
    return "%s:%s" % (base, occurrence)


# -- the condition, as the ledger records it -------------------------------
def _record_event(store, conn, event):
    """One event at the revision its entity is at (the ledger's own CAS)."""
    revision = store.current_revision(conn, event.entity_type, event.entity_id)
    return store.append(conn, event, revision)


def _condition_events(conn, entity):
    out = []
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq", (CONDITION_ENTITY, entity)):
        try:
            out.append(json.loads(row["payload"] or "{}"))
        except ValueError:
            out.append({"state": "unreadable"})
    return out


def open_condition(store, conn, code, digest, *, at=None, parts=None):
    """The open occurrence of this condition: the last one if it is still open.

    `parts` is the condition's subject as the caller named it (a lane, a ticket,
    a ceiling): it is recorded with the open event so a reader that could not
    take this tick's reading can find the conditions its failed read would
    otherwise have closed (`open_conditions`).
    """
    _text(code, "open_condition", "code")
    _text(digest, "open_condition", "digest")
    entity = "%s:%s" % (code, digest[:16])
    history = _condition_events(conn, entity)
    opens = [one for one in history if one.get("state") == "open"]
    if history and history[-1].get("state") == "open":
        last = history[-1]
        return {"entity": entity, "code": code, "digest": digest,
                "occurrence": int(last.get("occurrence") or 1),
                "key": last.get("key") or key_for(code, digest),
                "new": False, "opened": False}
    occurrence = len(opens) + 1
    key = key_for(code, digest, occurrence)
    stamp = clock.now(at)
    _record_event(store, conn, ifc.Event(
        event_id="condition:%s:%d:open" % (entity, occurrence), kind="state",
        entity_type=CONDITION_ENTITY, entity_id=entity, at=stamp,
        payload={"state": "open", "code": code, "digest": digest,
                 "occurrence": occurrence, "key": key, "at": stamp,
                 "parts": [list(one) for one in (parts or ())]}))
    return {"entity": entity, "code": code, "digest": digest,
            "occurrence": occurrence, "key": key,
            "new": occurrence == 1, "opened": True}


def open_conditions(conn, *, code=None, part=None):
    """Every open condition, optionally of one code naming one (name, value) part.

    This is the reader a stage uses when the tick could **not** read the fact the
    condition stands for: the condition stays open on a failed reading, so the
    caller finds it here by the subject it recorded with it.
    """
    out = []
    for row in conn.execute(
            "SELECT DISTINCT entity_id FROM events WHERE entity_type=?",
            (CONDITION_ENTITY,)).fetchall():
        history = _condition_events(conn, row["entity_id"])
        if not history or history[-1].get("state") != "open":
            continue
        last = history[-1]
        if code is not None and last.get("code") != code:
            continue
        parts = [tuple(one) for one in (last.get("parts") or ())
                 if isinstance(one, (list, tuple)) and len(one) == 2]
        if part is not None and not any(
                str(one[0]) == str(part[0]) and str(one[1]) == str(part[1])
                for one in parts):
            continue
        out.append({"entity": row["entity_id"], "code": last.get("code"),
                    "parts": parts,
                    "occurrence": int(last.get("occurrence") or 1)})
    return out


def clear_conditions(store, conn, keep, *, blind=(), at=None):
    """Close a condition only where this tick positively read the opposite (B3).

    `keep` is every condition the tick saw this tick; `blind` is every condition
    whose **reading failed** — the fact it stands for was not answered, so the
    tick cannot say it was cured and the condition stays open. Nothing else
    closes a condition: a kind that stops being reported because its read failed
    is a condition still standing, not a cure.
    """
    stamp = clock.now(at)
    blind = set(blind or ())
    closed = []
    rows = conn.execute(
        "SELECT DISTINCT entity_id FROM events WHERE entity_type=?",
        (CONDITION_ENTITY,)).fetchall()
    for row in rows:
        entity = row["entity_id"]
        if entity in keep or entity in blind:
            continue
        history = _condition_events(conn, entity)
        if not history or history[-1].get("state") != "open":
            continue
        last = history[-1]
        occurrence = int(last.get("occurrence") or 1)
        _record_event(store, conn, ifc.Event(
            event_id="condition:%s:%d:closed" % (entity, occurrence),
            kind="state", entity_type=CONDITION_ENTITY, entity_id=entity,
            at=stamp, payload={"state": "closed", "occurrence": occurrence,
                               "at": stamp}))
        closed.append(entity)
    return closed


# -- the two write paths ---------------------------------------------------
def _gated(adapter, call):
    if not isinstance(adapter, outbound_gate.GatedTrackerAdapter):
        raise PageRefused(
            call, ifc.POLICY_REFUSED,
            "this page goes through the gate (STO-6); wrap the tracker with "
            "OutboundGate.gated_tracker")
    return adapter


def _read_back(adapter, ticket, key, remote_id, call="page"):
    """The comment's id, read back from the ticket's own list by that id."""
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
            raise PageRefused(call, ifc.ADAPTER_UNKNOWN,
                              "the comment is there without this page's key")
        return str(remote_id)
    raise PageRefused(call, ifc.ADAPTER_UNKNOWN,
                      "the comment %r is not in the ticket's list" % (remote_id,))


def _lookup(adapter, key, call="page"):
    try:
        found = adapter.lookup_by_key(key)
    except ifc.InterfaceRefused as exc:
        raise PageRefused(call, exc.code,
                          "the key %r cannot be looked up: %s"
                          % (key, exc.detail or exc.code)) from None
    if found is None or getattr(found, "kind", None) != "comment":
        raise PageRefused(call, ifc.ADAPTER_UNKNOWN,
                          "the key %r names no comment" % (key,))
    return found


def page(store, conn, writer, adapter, *, ticket, key, code, text, at=None,
         state_root=None):
    """One page for a readable store: gate, writer, read back by id, one event.

    Before anything is posted the key is looked up in the ledger and in the
    spill file: a page that is already there is returned, never posted twice.
    """
    ticket = _text(ticket, "page", "ticket")
    key = _text(key, "page", "key")
    code = _text(code, "page", "code")
    body = _text(text, "page", "text")
    adapter = _gated(adapter, "page")
    stored = posted(conn, key)
    if stored is not None:
        return stored
    if state_root is not None:
        spilled_one = spilled_key(state_root, key)
        if spilled_one is not None:
            return Page(key, ticket, "delivered", spilled_one["comment_id"],
                        spilled_one["remote_id"], spilled_one["at"], False,
                        int(spilled_one.get("occurrence") or 0))
    if writer is None:
        raise PageRefused("page", ifc.ARGUMENT_MISSING,
                          "the recorded path needs the remote writer")
    # The bytes the write is known by: what this adapter posts for a comment. An
    # adapter that puts its own note above the text says so (`comment_body`, as
    # `plan_body` says it for a plan) and appends the key itself; one that stores
    # what it is given gets the key line from here, and either way the writer's
    # hash is of the bytes that stand. The gate forwards the frozen methods only,
    # so the builder is read from the adapter below it (the seam
    # `remote_writes._watch` uses).
    shaped = getattr(adapter, "_inner", adapter)
    own = getattr(shaped, "comment_body", None)
    if not callable(own):
        own = getattr(adapter, "comment_body", None)
    if callable(own):
        # the adapter marks its own body (r27 2); this call hands the
        # caller's text, so the marker is on exactly once (E2E-A r43)
        call = lambda tracked, intent_key: tracked.comment(ticket, body,
                                                           intent_key)
    else:
        call = lambda tracked, intent_key: tracked.comment(
            ticket, remote_writes.body_with_key(body, intent_key), intent_key)
    try:
        outcome = writer.send(adapter, call, kind="page", target=ticket,
                              body=body, key=key)
    except remote_writes.RemoteWriteRefused as exc:
        raise PageRefused("page", exc.code, exc.detail) from None
    # The writer's own verdict decides, before the read-back: a page whose write
    # is in doubt (another text under the key, a content that differs) is
    # refused, not delivered because an object with the key happens to stand.
    settled = str(getattr(getattr(outcome, "intent", None), "state", "") or "")
    if settled not in ("CONFIRMED", "LANDED"):
        raise PageRefused(
            "page", ifc.ADAPTER_UNKNOWN,
            "the write is %s: %s" % (settled or "unrecorded",
                                     getattr(outcome, "why", "")
                                     or "no reason stated"))
    remote_id = getattr(getattr(outcome, "result", None), "remote_id", None)
    comment_id = _read_back(adapter, ticket, key, remote_id)
    found = _lookup(adapter, key)
    stamp = clock.now(at)
    payload = {"ticket": ticket, "comment_id": comment_id,
               "remote_id": str(getattr(found, "remote_id", remote_id)),
               "code": code,
               "text_hash": hashlib.sha256(
                   body.encode("utf-8", "surrogatepass")).hexdigest(),
               "at": stamp}
    _record_event(store, conn, ifc.Event(
        event_id="page:%s" % key, kind="page", entity_type=PAGE_ENTITY,
        entity_id=key, at=stamp, payload=payload))
    return Page(key, ticket, "delivered", comment_id, payload["remote_id"],
                stamp, True)


def page_unreadable(state_root, adapter, *, ticket, key, code, at=None,
                    policy=None, scanner=None):
    """The page for a store that cannot be read, remembered in the spill.

    The condition is claimed in the spill **before** the comment goes out, so a
    kill between the two, or a restart, finds the claim. A claim without a
    comment id is settled by the key on the ticket itself; only a key the
    tracker does not know is posted again. One condition is one comment for all
    ticks and restarts (X3).
    """
    """The page for a store that cannot be read: the raw tracker and the scan.

    This is the one call that touches the raw tracker (B2). The text is the
    module's constant plus the code; nothing about the store, its path or its
    rows is written. The delivery is spilled, because there is no store to hold
    the row.
    """
    ticket = _text(ticket, "page_unreadable", "ticket")
    key = _text(key, "page_unreadable", "key")
    code = _text(code, "page_unreadable", "code")
    if adapter is None:
        raise PageRefused("page_unreadable", ifc.ARGUMENT_MISSING,
                          "no tracker adapter")
    if isinstance(adapter, outbound_gate.GatedTrackerAdapter):
        raise PageRefused(
            "page_unreadable", ifc.POLICY_REFUSED,
            "this path is for the store that cannot be read; a gated tracker "
            "means the store answered, so the recorded path is the one to use")
    if policy is None:
        raise PageRefused("page_unreadable", ifc.POLICY_REFUSED,
                          "no data_policy: the page still passes the scan (STO-6)")
    known = spilled_key(state_root, key)
    if known is not None and known.get("comment_id"):
        return Page(key, ticket, "delivered", known["comment_id"],
                    known.get("remote_id", ""), known.get("at", ""), False)
    if known is not None and known.get("pending"):
        found = None
        try:
            found = adapter.lookup_by_key(key)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise PageRefused("page_unreadable", exc.code,
                                  "the key cannot be looked up: %s"
                                  % (exc.detail or exc.code)) from None
        if found is not None:
            entry = dict(known, comment_id=getattr(found, "remote_id", ""),
                         remote_id=str(getattr(found, "remote_id", "")))
            entry.pop("pending", None)
            spill(state_root, entry)
            return Page(key, ticket, "delivered", entry["comment_id"],
                        entry["remote_id"], entry.get("at", ""), False)
    spill(state_root, {"key": key, "ticket": ticket, "code": code,
                       "at": clock.now(at), "pending": True})
    body = "%s (%s)" % (UNREADABLE_TEXT, code)
    outbound_scan.require_allowed("write", ticket, body=body, policy=policy,
                                  scanner=scanner)
    stamp = clock.now(at)
    own = getattr(adapter, "comment_body", None)
    # a page's key line is what the read-back and the ledger look the page up
    # by: an adapter with no builder of its own gets it from here, as 
    # above does
    note = body if callable(own) else remote_writes.body_with_key(
        body, key)
    try:
        delivery = adapter.comment(ticket, note, key)
    except outbound_gate.OutboundGateRefused as exc:
        raise PageRefused("page_unreadable", exc.code, exc.reason) from None
    except ifc.InterfaceRefused as exc:
        raise PageRefused("page_unreadable", exc.code, exc.detail) from None
    remote_id = getattr(delivery, "remote_id", None)
    comment_id = _read_back(adapter, ticket, key, remote_id,
                            call="page_unreadable")
    entry = {"key": key, "ticket": ticket, "comment_id": comment_id,
             "remote_id": str(remote_id), "code": code,
             "text_hash": hashlib.sha256(
                 body.encode("utf-8", "surrogatepass")).hexdigest(), "at": stamp}
    spill(state_root, entry)
    return Page(key, ticket, "delivered", comment_id, str(remote_id), stamp,
                False)


def posted(conn, key):
    """The page this key already has in the ledger, or None."""
    row = conn.execute("SELECT payload FROM events WHERE id=?",
                       ("page:%s" % key,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        payload = {}
    return Page(key, payload.get("ticket", ""), "delivered",
                payload.get("comment_id", ""), payload.get("remote_id", ""),
                payload.get("at", ""), True)


def posted_any(conn, code, digest):
    """The page **any** occurrence of this condition has in the ledger, or None.

    `posted` asks for one occurrence's key. A condition that closed and came
    back stands at its next occurrence (`key_for`), and the receipt under that
    key is the same condition's page: a reader that asks only for the first
    occurrence's key reads a delivered page as undelivered for ever.
    """
    _text(code, "posted_any", "code")
    _text(digest, "posted_any", "digest")
    head = "page:%s%s:%s" % (KEY_PREFIX, code, digest[:16])
    row = conn.execute(
        "SELECT entity_id, payload FROM events WHERE id >= ? AND id < ? "
        "ORDER BY id LIMIT 1", (head, head + ";")).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        payload = {}
    return Page(row["entity_id"], payload.get("ticket", ""), "delivered",
                payload.get("comment_id", ""), payload.get("remote_id", ""),
                payload.get("at", ""), True)


# -- the spill -------------------------------------------------------------
def _root(state_root):
    if not isinstance(state_root, (str, os.PathLike)) or not str(state_root):
        raise PageRefused("spill", ifc.ARGUMENT_MISSING, "no state root")
    return Path(os.path.abspath(str(state_root)))


def spill_path(state_root):
    return _root(state_root) / SPILL_NAME


def aside_path(state_root):
    return _root(state_root) / ASIDE_NAME


def _append(path, entry):
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True, ensure_ascii=True) + "\n"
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


def spill(state_root, entry):
    """Append one delivery; a failure is named, never lost."""
    return _append(spill_path(state_root), entry)


def aside(state_root, raw, why):
    """Move one unusable line aside under its own name; return that path."""
    folder = aside_path(state_root)
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(str(raw).encode("utf-8", "surrogatepass")
                            ).hexdigest()[:16]
    path = folder / ("%s.line" % digest)
    try:
        path.write_text(str(raw) + "\n", encoding="utf-8")
    except OSError as exc:
        raise PageRefused("aside", ifc.SPOOL_UNREADABLE,
                          "%s cannot be written (%s)"
                          % (path, type(exc).__name__)) from None
    return {"path": str(path), "why": why}


def spilled(state_root):
    """(entries, unusable lines) the spill file holds; an unreadable file refuses."""
    path = spill_path(state_root)
    if not path.is_file():
        return [], []
    try:
        lines = gate_base.lines_of(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PageRefused("spilled", ifc.SPOOL_UNREADABLE,
                          "%s cannot be read (%s)"
                          % (path, type(exc).__name__)) from None
    entries, unusable = [], []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            unusable.append({"line": number, "raw": line, "why": "not JSON"})
            continue
        if not isinstance(entry, dict) or not entry.get("key") \
                or not entry.get("ticket"):
            unusable.append({"line": number, "raw": line,
                             "why": "no key or ticket"})
            continue
        if not entry.get("comment_id"):
            # a line written before the comment: the condition is claimed, the
            # delivery is not known yet (X3, a store that cannot be read)
            entries.append(dict(entry, pending=True))
            continue
        entries.append(entry)
    return entries, unusable


def spilled_key(state_root, key):
    """The line this key already has: a delivered one before a claim (Z3).

    A claim written before the comment and a delivered line after it are two
    lines of one condition; the delivered one answers, so a tick that can read
    the store again does not claim the same condition a second time.
    """
    entries, _unusable = spilled(state_root)
    pending = None
    for entry in entries:
        if entry.get("key") != key:
            continue
        if entry.get("comment_id"):
            return entry
        if pending is None:
            pending = entry
    return pending


def drain(state_root, conn, store, *, at=None):
    """Record what the spill holds; rewrite through a temp file (B10).

    A line it cannot use is moved aside under its own name and named; a line it
    cannot record stays in the file. The rewrite goes to a temporary file in the
    same folder and is swapped in with `os.replace`, so a kill during it leaves
    the old file whole.
    """
    path = spill_path(state_root)
    entries, unusable = spilled(state_root)
    recorded, kept, moved = [], [], []
    pending = [one for one in entries if one.get("pending")]
    entries = [one for one in entries if not one.get("pending")]
    for line in unusable:
        moved.append(dict(aside(state_root, line["raw"], line["why"]),
                          line=line["line"]))
    for entry in entries:
        if posted(conn, entry["key"]) is not None:
            recorded.append(entry["key"])
            continue
        try:
            _record_event(store, conn, ifc.Event(
                event_id="page:%s" % entry["key"], kind="page",
                entity_type=PAGE_ENTITY, entity_id=entry["key"],
                at=clock.now(at or entry.get("at")),
                payload={"ticket": entry["ticket"],
                         "comment_id": entry["comment_id"],
                         "remote_id": entry.get("remote_id", ""),
                         "code": entry.get("code", ""),
                         "text_hash": entry.get("text_hash", ""),
                         "at": clock.now(entry.get("at")),
                         "from_spill": True}))
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.DUPLICATE_EVENT:
                recorded.append(entry["key"])
                continue
            kept.append(entry)
            continue
        recorded.append(entry["key"])
    # a claim whose page the ledger now holds needs no line of its own (Z3)
    pending = [one for one in pending if posted(conn, one["key"]) is None]
    if path.is_file():
        folder = path.parent
        folder.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(".%s.tmp" % path.name)
        try:
            with open(str(temporary), "w", encoding="utf-8") as stream:
                for entry in list(kept) + list(pending):
                    stream.write(json.dumps(entry, sort_keys=True,
                                            ensure_ascii=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(str(temporary), str(path))
        except OSError as exc:
            try:
                os.unlink(str(temporary))
            except OSError:
                pass
            raise PageRefused("drain", ifc.SPOOL_UNREADABLE,
                              "%s cannot be rewritten (%s)"
                              % (path, type(exc).__name__)) from None
    return {"recorded": recorded,
            "kept": [one["key"] for one in kept]
            + [one["key"] for one in pending],
            "pending": len(pending),
            "moved_aside": moved, "unusable": len(unusable)}
