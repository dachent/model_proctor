#!/usr/bin/env python3
"""closure_store — S6's closure record, its acceptance items and its findings.

The sprint 2 ruling S2-2 replaced the S6-IF interface lane: **no table, no
schema change**. What the closure record needs is carried as ledger events
(`Ledger.append`, revision CAS, `state_to` NULL), so the record has the log's
own guarantees — appended once, chained, one revision per change, never updated
or deleted — and no frozen file moves for it.

Two entity types, one module:

  * `closure_record`, entity id = the ticket key. One record per ticket. The
    events are `issued` and `cleared`; the current record is the last `issued`
    that no later `cleared` follows. The record carries the three things CLO-1
    R24 names — the acceptance text's hash, the landed commit and the verdict
    (or the owner's waivers) — and its own `record_hash` over exactly those, so
    a record made stale by an amended item, another commit or another verdict is
    a different hash and a later reader cannot mistake it for current.
  * `closure_finding`, entity id = the finding's id. A finding is `open` or
    `closed`; a finding closed with the lead's reason needs no owning ticket
    (CLO-3 R24), an open one does (a residual without an open owning ticket
    refuses close).

Acceptance items live **inside** the record event, each with the hash of its own
text: an item whose text changed is another hash, and a receipt bound to the old
hash binds nothing (CLO-1 R11).

**Reads count found, read and failed** (CTL-2): every read returns the counts
and a row that cannot be decoded is `failed`, never absent. A failed read is a
refusal — an unreadable record event must not read as "no record", which is the
way a cleared field would look like a closeable ticket.

A store that is busy surfaces as the ledger's own `InterfaceRefused` with
`lock_held` (the frozen word for it), not as a `ClosureRefused`: a caller that
catches only this module's refusal would read a busy store as a clean one (N8).

Every write runs inside the caller's transaction (`store.unit(conn)`, the
ledger's own unit) and re-reads the revision inside it: the CAS the caller
supplied is compared where the event is written, so a lost race writes nothing.
Success is returned only after COMMIT returned.

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from typing import Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureStore"
STORE_NAME = "closure_store"
RECORD_ENTITY = "closure_record"
FINDING_ENTITY = "closure_finding"
RECORD_ACTIONS = ("issued", "cleared")
FINDING_STATES = ("open", "closed")
#: The one event kind per entity: a record is a decision, a finding is a note.
RECORD_KIND = "decision"
FINDING_KIND = "note"
#: What the record hash covers: the artefact the record was issued for, not the
#: moment it was issued or who issued it.
HASH_FIELDS = ("ticket_key", "acceptance_text_hash", "landed_commit",
               "verdict_id", "waiver_ids", "items", "source_id", "serial")
#: Every field of an item: a swapped receipt or observable is another hash, so a
#: record made stale by one is never the record that was issued (N1, CLO-1 R24).
ITEM_FIELDS = ("item", "text_hash", "receipt_id", "observed")
CLOSING_SUFFIX = "-closed"

CODES = (
    "closure_argument_missing",
    "closure_store_unreadable",
    "record_stale",
    "record_unissued",
    "record_undecodable",
    "record_incomplete",
    "finding_exists",
    "finding_unknown",
    "finding_closed",
    "finding_reason_missing",
    "finding_not_closable",
)


class ClosureRefused(RuntimeError):
    """A documented refusal of this module; the counts are attached when read."""

    def __init__(self, call, code, detail=None, counts=None):
        if code not in CODES:
            raise ValueError("%r is not a documented refusal code of %s"
                             % (code, STORE_NAME))
        self.call = str(call)
        self.code = code
        self.detail = detail
        self.counts = dict(counts or {})
        parts = [f"{INTERFACE}.{self.call} refused: {code}"]
        if self.counts:
            parts.append("found {found}, read {read}, failed {failed}".format(
                **{name: self.counts.get(name, 0)
                   for name in ("found", "read", "failed")}))
        if detail:
            parts.append(str(detail))
        super().__init__(": ".join(parts))


# ---------------------------------------------------------------------------
# The values.
# ---------------------------------------------------------------------------

class Record:
    """One issued closure record, as its event holds it."""

    __slots__ = ("ticket_key", "revision", "action", "acceptance_text_hash",
                 "landed_commit", "verdict_id", "waiver_ids", "items",
                 "record_hash", "issued_at", "issued_by", "source_id", "reason",
                 "serial")

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values.get(name))

    @property
    def current(self):
        return self.action == "issued"

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}


class Finding:
    """One finding of the runner, the governor or the council (CLO-3)."""

    __slots__ = ("finding_id", "ticket_key", "source", "summary",
                 "owner_ticket", "state", "revision", "opened_at", "opened_by",
                 "closed_at", "closed_by", "close_reason")

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values.get(name))

    @property
    def open(self):
        return self.state == "open"

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}


class Reading:
    """One read: the rows it found, the counts, and the code when it failed."""

    __slots__ = ("rows", "counts", "code", "detail")

    def __init__(self, rows=(), counts=None, code=None, detail=""):
        self.rows = tuple(rows)
        self.counts = dict(counts or {"found": 0, "read": 0, "failed": 0})
        self.code = code
        self.detail = detail

    @property
    def ok(self):
        return self.code is None

    def require(self, call):
        """The rows, or a refusal that carries the counts (never an empty read)."""
        if not self.ok:
            raise ClosureRefused(call, self.code, self.detail,
                                 counts=self.counts)
        return self.rows

    def as_dict(self):
        out = {"ok": self.ok, "found": self.counts.get("found", 0),
               "read": self.counts.get("read", 0),
               "failed": self.counts.get("failed", 0),
               "rows": [row.as_dict() for row in self.rows]}
        if not self.ok:
            out["code"] = self.code
            out["detail"] = self.detail
        return out


# ---------------------------------------------------------------------------
# The hash: one rendering, so a record compared twice is the same number.
# ---------------------------------------------------------------------------

def canonical_record(values):
    """The canonical text the record hash covers (no `repr`, sorted keys).

    Both lists are sorted first, so the order a caller happened to pass cannot
    change the hash: two writers of one record give one number.
    """
    body = {name: values.get(name) for name in HASH_FIELDS}
    body["items"] = sorted(
        [{"item": one.get("item"), "text_hash": one.get("text_hash"),
          "receipt_id": one.get("receipt_id"),
          "observed": one.get("observed")}
         for one in (body.get("items") or [])],
        key=lambda one: tuple(str(one[name]) for name in ITEM_FIELDS))
    body["waiver_ids"] = sorted(str(one) for one in (body.get("waiver_ids") or ()))
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)


def _hash_values(record):
    """The values the record hash covers, taken from a Record or a mapping."""
    if isinstance(record, dict):
        return {name: record.get(name) for name in HASH_FIELDS}
    return {"ticket_key": record.ticket_key,
            "acceptance_text_hash": record.acceptance_text_hash,
            "landed_commit": record.landed_commit,
            "verdict_id": record.verdict_id,
            "waiver_ids": list(record.waiver_ids or ()),
            "items": [dict(one) for one in (record.items or ())],
            "source_id": record.source_id,
            "serial": record.serial}


def record_hash(values):
    """CLO-1 R24: the hash of what the record was issued for."""
    return hashlib.sha256(canonical_record(values).encode("utf-8")).hexdigest()


def item_text_hash(text):
    """One item's text hash: the ledger's canonical text hash (CRLF -> LF)."""
    return ledger_module.text_hash(text)


def _now():
    return __import__("time").strftime("%Y-%m-%dT%H:%M:%S",
                                       __import__("time").gmtime())


def _text(call, name, value, required=False):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ClosureRefused(call, "closure_argument_missing",
                                 f"{name} is required")
        return value
    if not isinstance(value, str):
        raise ClosureRefused(call, "closure_argument_missing",
                             f"{name} must be a str, not "
                             f"{type(value).__name__}")
    if value.startswith("\ufeff"):
        raise ClosureRefused(call, "closure_argument_missing",
                             f"{name} starts with a byte-order mark")
    return value


def _revision(call, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ClosureRefused(call, "closure_argument_missing",
                             "expected_revision is a non-negative int")
    return value


def _store_refusal(call, error):
    return ClosureRefused(
        call, "closure_store_unreadable",
        f"the store could not be read or written: {type(error).__name__}: "
        f"{error}")


def _payload_text(payload):
    """The stored payload text; a value SQLite cannot hold is refused here."""
    try:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ClosureRefused("write", "closure_argument_missing",
                             f"the payload is not JSON: {exc}") from None


def _decode(text):
    """(payload, None) or (None, why): a row that cannot be decoded is failed."""
    try:
        payload = json.loads(text or "")
    except (TypeError, ValueError) as exc:
        return None, f"the payload is not JSON: {exc}"
    if not isinstance(payload, dict):
        return None, "the payload is not a record"
    return payload, None


def _text_field(call, payload, name, required=True):
    """One text field of a stored payload, or a refusal that says which."""
    value = payload.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ClosureRefused(call, "record_undecodable",
                                 f"the event does not carry {name}")
        return None
    if not isinstance(value, str):
        raise ClosureRefused(call, "record_undecodable",
                             f"{name} is {type(value).__name__}, not text")
    return value


def _cleared(row):
    """Does this record event clear the ticket's record (C6's serial)?"""
    payload, _why = _decode(row["payload"])
    return bool(payload) and payload.get("action") == "cleared"


def _record(call, payload, revision):
    """The one place a record event is turned into a Record (B7).

    Every field is checked here: an event that holds only `{"action": "issued"}`
    is not a record with empty fields, it is `record_undecodable`.
    """
    action = payload.get("action")
    if action not in RECORD_ACTIONS:
        raise ClosureRefused(call, "record_undecodable",
                             f"the record event carries no action it knows: "
                             f"{action!r}")
    ticket_key = _text_field(call, payload, "ticket_key")
    if action == "cleared":
        return Record(ticket_key=ticket_key, revision=revision, action=action,
                      reason=_text_field(call, payload, "reason"),
                      record_hash=_text_field(call, payload, "record_hash", False),
                      issued_at=_text_field(call, payload, "at", False),
                      issued_by=_text_field(call, payload, "by", False))
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ClosureRefused(
            call, "record_undecodable",
            f"items is a non-empty list of items, not "
            f"{type(items).__name__}")
    stamped = []
    for one in items:
        if not isinstance(one, dict):
            raise ClosureRefused(
                call, "record_undecodable",
                f"an item is an object, not {type(one).__name__}")
        item_id = _text_field(call, one, "item")
        digest = _text_field(call, one, "text_hash")
        receipt_id = _text_field(call, one, "receipt_id", False)
        observed = _text_field(call, one, "observed", False)
        stamped.append({"item": item_id, "text_hash": digest,
                        "text": _text_field(call, one, "text", False),
                        "receipt_id": receipt_id or None,
                        "observed": observed or None})
    waivers = payload.get("waiver_ids", [])
    if waivers is None:
        waivers = []
    if not isinstance(waivers, list) or             any(not isinstance(one, str) or not one.strip() for one in waivers):
        raise ClosureRefused(
            call, "record_undecodable",
            f"waiver_ids is a list of ids, not {type(waivers).__name__}")
    verdict_id = _text_field(call, payload, "verdict_id", False)
    if not verdict_id and not waivers:
        raise ClosureRefused(
            call, "record_undecodable",
            "the record names neither a verdict nor a waiver (AB-1)")
    return Record(
        ticket_key=ticket_key, revision=revision, action=action,
        acceptance_text_hash=_text_field(call, payload, "acceptance_text_hash"),
        landed_commit=_text_field(call, payload, "landed_commit"),
        verdict_id=verdict_id, waiver_ids=tuple(waivers),
        items=tuple(stamped), record_hash=_text_field(call, payload, "record_hash"),
        issued_at=_text_field(call, payload, "at", False),
        issued_by=_text_field(call, payload, "by", False),
        source_id=_text_field(call, payload, "source_id", False),
        serial=payload.get("serial"))


def _finding(call, payload, revision):
    """The one place a finding event is turned into a Finding (B7)."""
    state = payload.get("state")
    if state not in FINDING_STATES:
        raise ClosureRefused(call, "record_undecodable",
                             f"the finding event carries no state it knows: "
                             f"{state!r}")
    return Finding(
        finding_id=_text_field(call, payload, "finding_id"),
        ticket_key=_text_field(call, payload, "ticket_key"),
        source=_text_field(call, payload, "source"),
        summary=_text_field(call, payload, "summary"),
        owner_ticket=_text_field(call, payload, "owner_ticket", False),
        state=state, revision=revision,
        opened_at=_text_field(call, payload, "opened_at", False),
        opened_by=_text_field(call, payload, "opened_by", False),
        closed_at=_text_field(call, payload, "closed_at", False),
        closed_by=_text_field(call, payload, "closed_by", False),
        close_reason=_text_field(call, payload, "close_reason", False))


# ---------------------------------------------------------------------------
# The store.
# ---------------------------------------------------------------------------

class ClosureStore:
    """S6's record and findings on the ledger's connection (S2-2)."""

    def __init__(self, ledger):
        conn = ledger.connection() if hasattr(ledger, "connection") else ledger
        if conn is None or not hasattr(conn, "execute"):
            raise ClosureRefused("start", "closure_argument_missing",
                                 "a ClosureStore is built on the ledger's "
                                 "connection")
        self._ledger = ledger if hasattr(ledger, "append") else \
            ledger_module.Ledger(conn=conn)
        self._conn = conn

    def connection(self):
        return self._conn

    # -- events ------------------------------------------------------------
    def _events(self, conn, entity_type, entity_id, call):
        try:
            rows = conn.execute(
                "SELECT seq, revision_after, payload FROM events "
                "WHERE entity_type=? AND entity_id=? ORDER BY seq",
                (entity_type, entity_id)).fetchall()
        except sqlite3.Error as exc:
            raise _store_refusal(call, exc) from None
        return rows

    def _append(self, conn, event_id, entity_type, entity_id, ticket_key,
                payload, expected_revision, at):
        try:
            return self._ledger.append(conn, ifc.Event(
                event_id=event_id,
                kind=RECORD_KIND if entity_type == RECORD_ENTITY else FINDING_KIND,
                entity_type=entity_type, entity_id=entity_id, at=at,
                actor_role="governor", ticket_key=ticket_key,
                state_from=None, state_to=None,
                payload=payload), expected_revision)
        except ifc.InterfaceRefused as exc:
            if exc.code in (ifc.STALE_REVISION, ifc.DUPLICATE_EVENT):
                raise ClosureRefused(
                    "append", "record_stale",
                    f"{entity_type} {entity_id!r} moved: {exc.detail}") from None
            raise
        except sqlite3.Error as exc:
            raise _store_refusal("append", exc) from None

    # -- the record --------------------------------------------------------
    def read_record(self, conn, ticket_key):
        """The ticket's current record (`None` when cleared), with the counts.

        The stored `record_hash` is **recomputed** from the record's own fields:
        a record that says it is the record for one acceptance text, one commit,
        one verdict and these receipts is not believed, it is checked. A hash
        that does not recompute is `record_undecodable`, never a record (N1).
        """
        _text("read_record", "ticket_key", ticket_key, required=True)
        conn = conn if conn is not None else self._conn
        rows = self._events(conn, RECORD_ENTITY, ticket_key, "read_record")
        records = []
        failed = []
        for row in rows:
            payload, why = _decode(row["payload"])
            if payload is None:
                failed.append(why)
                continue
            try:
                record = _record("read_record", payload,
                                 int(row["revision_after"] or 0))
            except ClosureRefused as exc:
                failed.append(exc.detail)
                continue
            if record.action == "issued":
                recomputed = record_hash(_hash_values(record))
                if recomputed != record.record_hash:
                    failed.append(
                        f"revision {record.revision}: it carries "
                        f"{record.record_hash!r} and hashes to {recomputed!r}")
                    continue
            records.append(record)
        counts = {"found": len(rows), "read": len(records),
                  "failed": len(failed)}
        if failed:
            return Reading((), counts, "record_undecodable",
                           "; ".join(failed[:3]))
        current = None
        for one in records:
            current = one if one.action == "issued" else None
        return Reading([current] if current is not None else [], counts)

    def current(self, conn, ticket_key):
        """The current record, or `None`; an unreadable one refuses."""
        rows = self.read_record(conn, ticket_key).require("current")
        return rows[0] if rows else None

    def serial(self, conn, ticket_key):
        """The serial a record issued now carries: the ticket's cleared records.

        A record issued after a cleared one is another record even with the same
        facts, so the owner's old DONE line never works again (C6).
        """
        _text("serial", "ticket_key", ticket_key, required=True)
        conn = conn if conn is not None else self._conn
        rows = self._events(conn, RECORD_ENTITY, ticket_key, "serial")
        return sum(1 for row in rows if _cleared(row))

    def revision(self, conn, ticket_key):
        """The ticket's next expected revision: the record's, or 0."""
        conn = conn if conn is not None else self._conn
        try:
            return self._ledger.current_revision(conn, RECORD_ENTITY, ticket_key)
        except sqlite3.Error as exc:
            raise _store_refusal("revision", exc) from None

    def issue_record(self, conn, ticket_key, acceptance_text, landed_commit,
                     expected_revision, verdict_id=None, waiver_ids=(),
                     items=(), issued_by="governor", source_id=None, at=""):
        """One record for one ticket, inside the caller's transaction.

        `acceptance_text` is the ticket's acceptance text as it was read; its
        hash is the ledger's canonical text hash. Every item is
        `(item, text, receipt_id, observed)`; the store stamps each item's
        `text_hash`, so an amended item is another record and never the same one.
        A record without items, without the landed commit or without a verdict or
        a waiver is refused (`record_incomplete`): it would bind nothing.
        """
        conn = conn if conn is not None else self._conn
        _text("issue_record", "ticket_key", ticket_key, required=True)
        for name, value in (("acceptance_text", acceptance_text),
                            ("landed_commit", landed_commit)):
            if value is None or (isinstance(value, str) and not value.strip()):
                raise ClosureRefused(
                    "issue_record", "record_incomplete",
                    f"{name} is what the record is issued for; a record without "
                    f"it names no artefact (CLO-1 R24)")
            _text("issue_record", name, value, required=True)
        _text("issue_record", "issued_by", issued_by)
        _revision("issue_record", expected_revision)
        if waiver_ids is not None and not isinstance(waiver_ids, (list, tuple)):
            raise ClosureRefused(
                "issue_record", "record_incomplete",
                f"waiver_ids is a list of ids, not {type(waiver_ids).__name__}")
        waiver_ids = tuple(_text("issue_record", "a waiver id", one,
                                 required=True) for one in (waiver_ids or ()))
        verdict_id = _text("issue_record", "verdict_id", verdict_id)
        if not verdict_id and not waiver_ids:
            raise ClosureRefused(
                "issue_record", "record_incomplete",
                "a record carries the A/B verdict or the owner's waivers "
                "(AB-1); it was given neither")
        stamped = self._items(items)
        if not stamped:
            raise ClosureRefused(
                "issue_record", "record_incomplete",
                "a record without acceptance items binds nothing (CLO-1)")
        at = at if isinstance(at, str) and at.strip() else _now()
        # the reader normalises a blank optional field to None (`_text_field`);
        # the hash must cover the normal form, or a record with no owner rule
        # hashes one source and decodes another and is refused as altered
        source_id = _text_field("issue_record", {"source_id": source_id},
                                "source_id", False)
        serial = self.serial(conn, ticket_key)
        values = {
            "ticket_key": ticket_key,
            "acceptance_text_hash": item_text_hash(acceptance_text),
            "landed_commit": landed_commit, "verdict_id": verdict_id or None,
            "waiver_ids": list(waiver_ids), "items": stamped,
            "source_id": source_id, "serial": serial,
        }
        payload = dict(values, action="issued", at=at, by=issued_by,
                       source_id=source_id,
                       record_hash=record_hash(values))
        with self._unit(conn):
            # the revision is read where the event is written: a caller's check
            # before the transaction is a race (S2's round-2 lesson)
            revision = self.revision(conn, ticket_key)
            if revision != expected_revision:
                raise ClosureRefused(
                    "issue_record", "record_stale",
                    f"ticket {ticket_key!r} has revision {revision}, not "
                    f"{expected_revision}: the record changed since it was read")
            self._append(conn, "%s:%s:%d" % (RECORD_ENTITY, ticket_key,
                                             expected_revision + 1),
                         RECORD_ENTITY, ticket_key, ticket_key, payload,
                         expected_revision, at)
            # the answer is the record this call wrote, read inside its own unit:
            # a later writer's record is never returned as this caller's (B8)
            written = self.current(conn, ticket_key)
            if written is None or written.record_hash != payload["record_hash"]:
                raise ClosureRefused(
                    "issue_record", "record_stale",
                    "the record just written is not the current one")
            return written

    def clear_record(self, conn, ticket_key, reason, expected_revision,
                     cleared_by="governor", at=""):
        """Clear the ticket's current record (CLO-1 R11); a cleared one stays cleared."""
        conn = conn if conn is not None else self._conn
        _text("clear_record", "ticket_key", ticket_key, required=True)
        _text("clear_record", "reason", reason, required=True)
        _revision("clear_record", expected_revision)
        at = at if isinstance(at, str) and at.strip() else _now()
        with self._unit(conn):
            current = self.current(conn, ticket_key)
            if current is None:
                raise ClosureRefused(
                    "clear_record", "record_unissued",
                    f"ticket {ticket_key!r} has no current record to clear")
            revision = self.revision(conn, ticket_key)
            if revision != expected_revision:
                raise ClosureRefused(
                    "clear_record", "record_stale",
                    f"ticket {ticket_key!r} has revision {revision}, not "
                    f"{expected_revision}")
            payload = {"action": "cleared", "ticket_key": ticket_key,
                       "record_hash": current.record_hash, "reason": reason,
                       "at": at, "by": cleared_by}
            self._append(conn, "%s:%s:%s%s" % (RECORD_ENTITY, ticket_key,
                                              revision, CLOSING_SUFFIX),
                         RECORD_ENTITY, ticket_key, ticket_key, payload,
                         revision, at)
            written = self.current(conn, ticket_key)
            if written is not None:
                raise ClosureRefused(
                    "clear_record", "record_stale",
                    "the clear is written and a record is still current")
            return written

    @staticmethod
    def _items(items):
        """Every item with its own text hash; a caller's hash must agree."""
        if items is not None and not isinstance(items, (list, tuple)):
            raise ClosureRefused(
                "issue_record", "record_incomplete",
                f"items is a list of items, not {type(items).__name__}")
        stamped = []
        seen = set()
        for entry in items or ():
            if isinstance(entry, (list, tuple)):
                if len(entry) < 2:
                    raise ClosureRefused(
                        "issue_record", "record_incomplete",
                        "an item is (item, text[, receipt_id[, observed]])")
                item_id, text = entry[0], entry[1]
                receipt_id = entry[2] if len(entry) > 2 else None
                observed = entry[3] if len(entry) > 3 else None
            elif isinstance(entry, dict):
                item_id = entry.get("item")
                text = entry.get("text")
                receipt_id = entry.get("receipt_id")
                observed = entry.get("observed")
            else:
                raise ClosureRefused("issue_record", "record_incomplete",
                                     f"an item is not a value: {entry!r}")
            _text("issue_record", "an item's id", item_id, required=True)
            _text("issue_record", "an item's text", text, required=True)
            if item_id in seen:
                raise ClosureRefused(
                    "issue_record", "record_incomplete",
                    f"two acceptance items carry the id {item_id!r}")
            seen.add(item_id)
            digest = item_text_hash(text)
            stamped.append({"item": item_id, "text_hash": digest,
                            "text": text,
                            "receipt_id": receipt_id or None,
                            "observed": observed or None})
            given = entry.get("text_hash") if isinstance(entry, dict) else None
            if given is not None and given != digest:
                raise ClosureRefused(
                    "issue_record", "record_incomplete",
                    f"item {item_id!r} carries a text hash that is not its "
                    f"text's: {given!r} is not {digest!r}")
        return stamped

    # -- findings ----------------------------------------------------------
    def record_finding(self, conn, finding_id, ticket_key, source, summary,
                       owner_ticket=None, opened_by="governor", at=""):
        """One open finding; a second one under the same id is refused."""
        conn = conn if conn is not None else self._conn
        _text("record_finding", "finding_id", finding_id, required=True)
        _text("record_finding", "ticket_key", ticket_key, required=True)
        _text("record_finding", "source", source, required=True)
        _text("record_finding", "summary", summary, required=True)
        _text("record_finding", "owner_ticket", owner_ticket)
        at = at if isinstance(at, str) and at.strip() else _now()
        with self._unit(conn):
            revision = self._finding_revision(conn, finding_id)
            if revision:
                raise ClosureRefused(
                    "record_finding", "finding_exists",
                    f"finding {finding_id!r} is already recorded")
            payload = {"finding_id": finding_id, "ticket_key": ticket_key,
                       "source": source, "summary": summary, "state": "open",
                       "owner_ticket": owner_ticket or None,
                       "opened_at": at, "opened_by": opened_by}
            self._append(conn, "%s:%s:1" % (FINDING_ENTITY, finding_id),
                         FINDING_ENTITY, finding_id, ticket_key, payload, 0, at)
            written = self._finding_by_id(conn, finding_id)
            if written is None:
                raise ClosureRefused(
                    "record_finding", "finding_unknown",
                    "the finding just written cannot be read")
            return written

    def close_finding(self, conn, finding_id, by, reason, expected_revision,
                      at=""):
        """Close a finding, when the finding's own facts allow it (CLO-3 R24).

        The closed set (r33): a finding whose source is exactly `council` is the
        lead's to close with a reason; any other source is closed only while it
        names an owning ticket that this store holds and is not DONE
        (`closure_residual.owned_by`). Everything else is `finding_not_closable`:
        no source spelling is trimmed or folded, a reason alone closes no runner,
        review, disproof or CI finding, and a finding with no open owner ticket
        has no carrier for "its own evidence" here and stays open until one is.
        """
        conn = conn if conn is not None else self._conn
        _text("close_finding", "finding_id", finding_id, required=True)
        _text("close_finding", "by", by, required=True)
        if reason is None or not str(reason).strip():
            raise ClosureRefused(
                "close_finding", "finding_reason_missing",
                "a finding closed by the lead carries its reason (CLO-3 R24)")
        _text("close_finding", "reason", reason, required=True)
        _revision("close_finding", expected_revision)
        at = at if isinstance(at, str) and at.strip() else _now()
        with self._unit(conn):
            current = self._finding_by_id(conn, finding_id)
            if current is None:
                raise ClosureRefused(
                    "close_finding", "finding_unknown",
                    f"no finding {finding_id!r}")
            if current.state != "open":
                raise ClosureRefused(
                    "close_finding", "finding_closed",
                    f"finding {finding_id!r} is {current.state!r}")
            self._refuse_unclosable(conn, finding_id, current)
            revision = self._finding_revision(conn, finding_id)
            if revision != expected_revision:
                raise ClosureRefused(
                    "close_finding", "record_stale",
                    f"finding {finding_id!r} has revision {revision}, not "
                    f"{expected_revision}")
            payload = {"finding_id": finding_id,
                       "ticket_key": current.ticket_key,
                       "source": current.source, "summary": current.summary,
                       "state": "closed", "owner_ticket": current.owner_ticket,
                       "opened_at": current.opened_at,
                       "opened_by": current.opened_by, "closed_at": at,
                       "closed_by": by, "close_reason": reason}
            self._append(conn, "%s:%s:%d" % (FINDING_ENTITY, finding_id,
                                            revision + 1),
                         FINDING_ENTITY, finding_id, current.ticket_key,
                         payload, revision, at)
            written = self._finding_by_id(conn, finding_id)
            if written is None or written.state != "closed":
                raise ClosureRefused(
                    "close_finding", "finding_unknown",
                    "the close just written is not the finding")
            return written

    def _refuse_unclosable(self, conn, finding_id, current):
        """Only the two facts of CLO-3 R24 close a finding (r33)."""
        if current.source == "council":
            return                       # the lead's, with the reason above
        owner = current.owner_ticket
        if isinstance(owner, str) and owner.strip():
            try:
                import closure_residual
                if closure_residual.owned_by(conn, owner, current.ticket_key):
                    return
            except Exception:            # noqa: BLE001 - an unreadable owner holds
                pass
        raise ClosureRefused(
            "close_finding", "finding_not_closable",
            f"finding {finding_id!r} has source {current.source!r} and no open "
            f"owning ticket of this store: only a council finding is closed by "
            f"the lead's reason alone (CLO-3 R24); any other is closed by its "
            f"own evidence or while its owning ticket is open")

    def _finding_revision(self, conn, finding_id):
        rows = self._events(conn, FINDING_ENTITY, finding_id, "findings")
        return max((int(row["revision_after"] or 0) for row in rows), default=0)

    def _finding_by_id(self, conn, finding_id):
        rows = self._events(conn, FINDING_ENTITY, finding_id, "findings")
        if not rows:
            return None
        payload, why = _decode(rows[-1]["payload"])
        if payload is None:
            raise ClosureRefused("findings", "record_undecodable", why,
                                 counts={"found": len(rows), "read": 0,
                                         "failed": 1})
        return _finding("findings", payload, int(rows[-1]["revision_after"] or 0))

    def findings(self, conn, ticket_key=None):
        """Every finding of the ticket (or of the store), as its latest state."""
        conn = conn if conn is not None else self._conn
        _text("findings", "ticket_key", ticket_key)
        try:
            if ticket_key is None:
                ids = [row[0] for row in conn.execute(
                    "SELECT DISTINCT entity_id FROM events WHERE entity_type=? "
                    "ORDER BY entity_id", (FINDING_ENTITY,)).fetchall()]
            else:
                ids = [row[0] for row in conn.execute(
                    "SELECT DISTINCT entity_id FROM events WHERE entity_type=? "
                    "AND ticket_key=? ORDER BY entity_id",
                    (FINDING_ENTITY, ticket_key)).fetchall()]
        except sqlite3.Error as exc:
            raise _store_refusal("findings", exc) from None
        found = 0
        read = []
        failed = []
        for finding_id in ids:
            rows = self._events(conn, FINDING_ENTITY, finding_id, "findings")
            found += len(rows)
            payload, why = _decode(rows[-1]["payload"]) if rows else (None, "")
            if payload is None:
                failed.append(f"{finding_id}: {why}")
                continue
            try:
                read.append(_finding("findings", payload,
                                     int(rows[-1]["revision_after"] or 0)))
            except ClosureRefused as exc:
                failed.append(f"{finding_id}: {exc.detail}")
        counts = {"found": found, "read": len(read), "failed": len(failed)}
        if failed:
            return Reading((), counts, "record_undecodable",
                           "; ".join(failed[:3]))
        return Reading(read, counts)

    def open_findings(self, conn, ticket_key=None):
        """The findings that still hold something (never an unread empty list)."""
        return [one for one in self.findings(conn, ticket_key).require(
            "open_findings") if one.open]

    # -- the transaction ---------------------------------------------------
    def _unit(self, conn):
        """The ledger's one unit: BEGIN IMMEDIATE here, SAVEPOINT inside a caller's."""
        if hasattr(self._ledger, "unit"):
            return self._ledger.unit(conn)
        raise ClosureRefused("start", "closure_argument_missing",
                             "the store needs a ledger to write through")


# ---------------------------------------------------------------------------
# The command line (CTL-1: the same library the governor and the renderer call).
# ---------------------------------------------------------------------------

def open_ledger(path):
    """The one open path for a `control.db` (never a bare sqlite3.connect)."""
    try:
        return ledger_module.Ledger.open(path)
    except schema.SchemaRefused as exc:
        raise ClosureRefused("open", "closure_store_unreadable", str(exc)) \
            from None
    except sqlite3.Error as exc:
        raise _store_refusal("open", exc) from None


def _print(payload, code=0):
    print(json.dumps(payload, indent=2, sort_keys=True))
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read a ticket's closure record.")
    parser.add_argument("--db", required=True, help="the control.db to read")
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--findings", action="store_true",
                        help="print the ticket's findings instead of the record")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    ledger = None
    store = None
    try:
        ledger = open_ledger(args.db)
        store = ClosureStore(ledger)
        conn = store.connection()
        if args.findings:
            reading = store.findings(conn, args.ticket)
            body = {"ok": reading.ok, "ticket": args.ticket,
                    "counts": reading.counts,
                    "findings": [one.as_dict() for one in reading.rows]}
        else:
            reading = store.read_record(conn, args.ticket)
            # `ok` is the read, and only the read: `current` is whether a record
            # stands. A missing record is not a close and not a fault.
            body = {"ok": reading.ok, "ticket": args.ticket,
                    "current": bool(reading.rows),
                    "counts": reading.counts,
                    "record": reading.rows[0].as_dict() if reading.rows else None}
    except ClosureRefused as exc:
        return _print({"ok": False, "code": exc.code, "detail": exc.detail,
                       "counts": exc.counts},
                      2 if exc.code == "closure_store_unreadable" else 1)
    except ifc.InterfaceRefused as exc:
        return _print({"ok": False, "code": exc.code, "detail": exc.detail}, 2)
    finally:
        if ledger is not None:
            ledger.close()
    if not reading.ok:
        body["code"] = reading.code
        body["detail"] = reading.detail
    return _print(body, 0 if reading.ok else 1)


if __name__ == "__main__":
    sys.exit(main())
