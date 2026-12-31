#!/usr/bin/env python3
"""ledger — the one ledger on `control.db` (LED-1): events, revisions, the chain.

`Ledger` is the frozen interface (`core/interfaces.py::Ledger`) and nothing more:

  * `connection()` hands out the migrated connection this ledger owns. Every
    store is opened through `state_schema.open_control`, never a bare
    connection, so the pragmas (WAL, `synchronous=FULL`, foreign keys,
    recursive triggers, busy timeout), the version check and the object-by-object
    schema comparison are the shipped ones. A store that is unreadable, of
    another version or of another shape refuses there — it never reads as empty.
  * `append(conn, event, expected_revision)` runs **inside the caller's
    transaction**: it never commits and never opens one. P03, P04, P07 and P12
    compose it with their own writes.
  * `events(entity_type, entity_id)` is a read; `[]` is a legitimate answer.

Rules the store and this module share, so a lost race cannot write a wrong row
even when the read before it was stale:

1. **One revision rule (F2).** The entity's current revision is the highest
   `revision_after` recorded for `(entity_type, entity_id)`, 0 when there is
   none. `expected_revision` is compared with it, and the stored event carries
   `revision_before = current`, `revision_after = current + 1` — on every event,
   a state change or not. A caller never supplies either number; one it supplies
   is overwritten. `events_cas`, a unique index on
   `(entity_type, entity_id, revision_after)`, is the backstop.
2. **The log is append-only.** `events_no_update`, `events_no_delete` and the
   generated key guards refuse `UPDATE`, `DELETE`, `INSERT OR REPLACE`,
   `INSERT OR IGNORE` and an UPSERT on `events`.
3. **A creation happens once per entity**, starts in the entity's **initial
   state**, and a state step must start where the entity is. The current state
   is the entity's own row when it has one (the row is what a view renders),
   else the last state event. A second creation is refused and logged as an
   `events` row under the *request* — entity `request`, `ticket_key` NULL —
   never under the ticket: a refused creation in a ticket's history reads as
   work in every view. That refusal row **survives only if the caller commits
   its transaction**; a caller that rolls back loses it with its own work, and
   the typed refusal it received is the record it acts on.
4. **Types are checked, never coerced.** Every field is a `str` (or NULL where
   the column allows it), every revision an `int` — a `bool`, a numeric string,
   a float, bytes or an out-of-range integer is refused as `argument_missing`
   before anything is written (`True` is an `int` in Python and would otherwise
   have been stored as `1`, which is exactly the class of bug that made the
   chain and the row disagree). The payload must be JSON that SQLite can hold:
   `str` keys, no sets, no bytes, no NaN or infinity, no integer outside
   64-bit. The chain hash is then computed over the values **as they are
   stored** — read back and rehashed after the insert — so a stored row always
   recomputes.

The chain is computed, never supplied: `prev_hash` is the previous event's
`chain_hash` by `seq`, and `chain_hash` is the sha256 of a canonical JSON text
over named fields (never `repr` or `ast.dump`). `verify_chain` recomputes every
link; the anchor post compares the recomputed head with the head the tracker
holds.

**A row and its event are one unit.** Every writer below runs inside `_unit`:
its own `BEGIN IMMEDIATE` when the caller has no transaction, a `SAVEPOINT` when
it has one, and a rollback to that point on any refusal or error. So a caller
that catches a refusal and commits leaves neither the row nor the event behind.
Event ids carry the entity kind (`ticket:A:create`, `mission:A:create`) so two
entities with one id never collide, and a state step's id carries the revision
it produces, so `ACTIVE -> PAUSED -> ACTIVE` is three events.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from typing import List, NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402

EMPTY_HEAD = "0" * 64
KEY_PREFIX = "bvh:"

MANIFEST_PATH = "docs/g0/manifest.json"
# The plan's twelve step scopes (docs/g0/scopes/, the G0 manifest 4.5 records).
MANIFEST_SCOPE_IDS = ("S-IMP", "S1a", "S1b", "S2", "S4", "S-PLN", "S5", "S6",
                      "S7a", "S7b", "S8", "S10")
MANIFEST_RULING_COUNT = 9
_SHA = __import__("re").compile(r"^[0-9a-fA-F]{40}$")

CHAIN_FIELDS = ("id", "seq", "at", "kind", "entity_type", "entity_id", "actor",
                "actor_role", "ticket_key", "run_id", "state_from", "state_to",
                "revision_before", "revision_after", "evidence_hash", "sha256",
                "register_revision", "payload", "prev_hash")

INSERT_COLUMNS = ("id", "seq", "at", "kind", "entity_type", "entity_id",
                  "actor", "actor_role", "ticket_key", "run_id", "state_from",
                  "state_to", "revision_before", "revision_after",
                  "evidence_hash", "sha256", "register_revision", "payload",
                  "prev_hash", "chain_hash")

# The entity kind -> the row that carries its state, and the state it starts in.
STATE_ROWS = {
    "ticket": ("tickets", "key", "state"),
    "mission": ("missions", "id", "state"),
    "run": ("runs", "id", "state"),
    "attempt": ("attempts", "id", "state"),
    "plan": ("plans", "id", "state"),
    "lease": ("leases", "id", "state"),
    "grant": ("grants", "id", "state"),
    "hold": ("owner_holds", "id", "state"),
    "remote_write": ("remote_write_intents", "intent_id", "state"),
}
INITIAL_STATES = {
    "ticket": "PLAN_DRAFT",
    "mission": "CREATED",
    "run": "CREATED",
    "attempt": "OPEN",
    "plan": "DRAFT",
    "lease": "held",
    "grant": "pending",
    "hold": "held",
    "remote_write": "INTENDED",
}
# A/B runs are a status list, not a transition table in the schema (it has none),
# so the order is here and is checked by `advance_ab_run`.
AB_RUN_TRANSITIONS = {
    "queued": ("running", "aborted", "incomplete"),
    "running": ("complete", "failed", "aborted", "incomplete"),
    "incomplete": ("running", "aborted"),
    "complete": (),
    "failed": (),
    "aborted": (),
}
FINAL_VERDICTS = ("PASS", "FAIL", "NO OUTPUT CHANGE")
# PLN-2: an existing owner-authored plan is used as-is, with no plan council.
OWNER_PLAN_SOURCES = ("owner_comment", "owner_plan")
#: The owner's own act, as a line: `PLAN <KEY> <digest>` (S-PLN-C's P7). The
#: same line is the go for a generated plan and endorses *that* artifact.
_OWNER_LINE = re.compile(r"(?im)^[ \t>*\-]*PLAN[ \t]+([A-Za-z0-9][A-Za-z0-9._-]*)"
                         r"[ \t]+([0-9a-f]{64})[ \t]*$")
_INT_MIN, _INT_MAX = -2 ** 63, 2 ** 63 - 1
_SEQ_RETRIES = 5
_UNIT_COUNTER = [0]


class ManifestImport(NamedTuple):
    """What the pinned blob held, and what the store recorded of it."""

    manifest_id: str
    repo: str
    ref: str
    sha: str
    scope_count: int
    ruling_count: int
    scopes: dict
    rulings: tuple
    pusher_recorded: bool
    created: bool = True


class Waiver(NamedTuple):
    """One owner waiver of one item of one recorded verdict (AB-1)."""

    waiver_id: str
    verdict_id: str
    item: str
    owner_source_id: str
    text: str
    transferable: int


# ---------------------------------------------------------------------------
# The canonical rendering and the chain hash.
# ---------------------------------------------------------------------------

def canonical_text(values):
    """The canonical rendering the chain hash covers (no `repr`)."""
    return json.dumps({name: values.get(name) for name in CHAIN_FIELDS},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def chain_hash(prev_hash, values):
    """The hash of one event, given the previous link."""
    body = canonical_text(dict(values, prev_hash=prev_hash))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def text_hash(data):
    """A tracked text's canonical hash: CRLF and CR are LF, so a checkout agrees."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    normalised = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(normalised).hexdigest()


def state_path(kind, start, target):
    """A shortest legal path of states from `start` to `target`, or None."""
    table = schema.TRANSITIONS[kind]
    if start == target:
        return [start]
    seen = {start: [start]}
    frontier = [start]
    while frontier:
        upcoming = []
        for state in frontier:
            for nxt in table.get(state, ()):
                if nxt in seen:
                    continue
                seen[nxt] = seen[state] + [nxt]
                if nxt == target:
                    return seen[nxt]
                upcoming.append(nxt)
        frontier = upcoming
    return None


def _as_list(call, name, value):
    """A list of things; a string, a number or None is refused by name."""
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        raise ifc.InterfaceRefused(
            "Ledger", call, ifc.ARGUMENT_MISSING,
            f"{name} must be a list, not a {type(value).__name__}")
    try:
        return list(value)
    except TypeError:
        raise ifc.InterfaceRefused(
            "Ledger", call, ifc.ARGUMENT_MISSING,
            f"{name} must be a list, not a {type(value).__name__}") from None


def _clock(at):
    """The time an event carries: the caller's, or now in UTC (never empty).

    UTC, not local time: an event's `at` is compared with an approval's
    `created_at`, which is UTC, so a local stamp would read a comment made half an
    hour ago as later than the restore and let a spent approval through (r6, a1).
    """
    if isinstance(at, str) and at.strip():
        return at
    return __import__("time").strftime("%Y-%m-%dT%H:%M:%S",
                                       __import__("time").gmtime())


#: The one stored spelling of a moment: `YYYY-MM-DDTHH:MM:SS`, UTC, no offset.
_UTC_TEXT = __import__("re").compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$",
    __import__("re").ASCII)


def utc_text(interface, call, name, value):
    """One UTC spelling only, or "" — anything else refuses before the store.

    A restore's own time, an acceptance's and an approval's `created_at` are read
    against each other, so they are stored in one spelling: an offset, a word or a
    fractional second would be read as a moment nobody named (r6, a3). The
    interface and call are the caller's, so the refusal says whose it is.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    if not isinstance(value, str) or _UTC_TEXT.match(value) is None:
        raise ifc.InterfaceRefused(
            interface, call, ifc.ARGUMENT_MISSING,
            f"{name} is {value!r}; one spelling only "
            f"(YYYY-MM-DDTHH:MM:SS, UTC, no offset)")
    try:
        __import__("datetime").datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise ifc.InterfaceRefused(
            interface, call, ifc.ARGUMENT_MISSING,
            f"{name} is {value!r}, which is not a real day and time") from None
    return value


def _payload_text(payload):
    return json.dumps(payload or {}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused("Ledger", call, code, detail)


# ---------------------------------------------------------------------------
# Types: checked, never coerced.
# ---------------------------------------------------------------------------

def _has_surrogate(text):
    """A lone surrogate cannot be encoded as UTF-8, so it cannot be stored."""
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)


def _check_text(call, name, value, required=False):
    if value is None:
        if required:
            _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is required")
        return
    if type(value) is not str:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} must be a string, not {type(value).__name__}")
    if _has_surrogate(value):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} holds a lone surrogate, which is not text a store can "
                f"hold")
    if required and not value:
        _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is required")


def _check_int(call, name, value, minimum=0):
    if value is None:
        return
    if type(value) is not int:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} must be an integer, not {type(value).__name__}")
    if value < minimum:
        _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is negative")
    if not _INT_MIN <= value <= _INT_MAX:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} does not fit a 64-bit integer")


def _check_json(call, name, value, path=""):
    where = path or name
    if value is None or type(value) is bool:
        return
    if type(value) is str:
        if _has_surrogate(value):
            _refuse(call, ifc.ARGUMENT_MISSING,
                    f"{where} holds a lone surrogate, which is not JSON")
        return
    if type(value) is int:
        if not _INT_MIN <= value <= _INT_MAX:
            _refuse(call, ifc.ARGUMENT_MISSING,
                    f"{where} is an integer SQLite cannot hold")
        return
    if type(value) is float:
        if not math.isfinite(value):
            _refuse(call, ifc.ARGUMENT_MISSING,
                    f"{where} is not a finite number")
        return
    if type(value) is list:
        for number, item in enumerate(value):
            _check_json(call, name, item, "%s[%d]" % (where, number))
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"{where} has a {type(key).__name__} key")
            if _has_surrogate(key):
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"{where} has a key with a lone surrogate")
            _check_json(call, name, item, "%s.%s" % (where, key))
        return
    _refuse(call, ifc.ARGUMENT_MISSING,
            f"{where} is a {type(value).__name__}, which is not JSON")


def _check_event(event):
    """Refuse every field a store cannot hold exactly as it was given."""
    _check_text("append", "event_id", event.event_id, required=True)
    _check_text("append", "entity_type", event.entity_type, required=True)
    _check_text("append", "entity_id", event.entity_id, required=True)
    _check_text("append", "kind", event.kind, required=True)
    _check_text("append", "at", event.at, required=True)
    _check_text("append", "actor", event.actor)
    _check_text("append", "actor_role", event.actor_role)
    _check_text("append", "ticket_key", event.ticket_key)
    _check_text("append", "run_id", event.run_id)
    _check_text("append", "state_from", event.state_from)
    _check_text("append", "state_to", event.state_to)
    _check_text("append", "evidence_hash", event.evidence_hash)
    _check_text("append", "sha256", event.sha256)
    _check_int("append", "register_revision", event.register_revision)
    if type(event.payload) is not dict:
        _refuse("append", ifc.ARGUMENT_MISSING,
                f"payload must be a dict, not {type(event.payload).__name__}")
    _check_json("append", "payload", event.payload, "payload")


# ---------------------------------------------------------------------------
# One unit of work.
# ---------------------------------------------------------------------------

def _store_refusal(call, error):
    """A raw sqlite error, said in words the caller can act on.

    The code is `lock_held` for a busy or locked store — the frozen list's word
    for it (the round-3 brief: the next frozen-file change documents it for
    `Ledger` and `LeaseStore`; it is the existing code, not a new one) — and
    `schema_refused` for a store that cannot be written at all or whose write
    failed on disk.
    """
    if isinstance(error, sqlite3.ProgrammingError):
        return ifc.InterfaceRefused(
            "Ledger", call, ifc.ARGUMENT_MISSING,
            "the connection is closed or cannot be used: nothing was written")
    if isinstance(error, sqlite3.IntegrityError):
        broken = str(error).lower()
        if "unique" in broken:
            return ifc.InterfaceRefused(
                "Ledger", call, ifc.DUPLICATE_EVENT,
                f"that row already exists: {error}")
        return ifc.InterfaceRefused(
            "Ledger", call, ifc.ARGUMENT_MISSING,
            f"a constraint the arguments break: {error}")
    message = str(error)
    lowered = message.lower()
    if "readonly" in lowered or "read-only" in lowered:
        return ifc.InterfaceRefused(
            "Ledger", call, ifc.SCHEMA_REFUSED,
            "the store is not writable (a read-only handle or volume); "
            "retrying does not help")
    if "locked" in lowered or "busy" in lowered:
        return ifc.InterfaceRefused(
            "Ledger", call, ifc.LOCK_HELD,
            "another writer holds the store, or this transaction's snapshot is "
            "stale: end the transaction and begin it again")
    if "disk i/o" in lowered or "disk full" in lowered:
        return ifc.InterfaceRefused(
            "Ledger", call, ifc.SCHEMA_REFUSED,
            "the store's write failed on disk; the transaction was rolled back "
            "and nothing of it is visible")
    if "no transaction is active" in lowered:
        return ifc.InterfaceRefused(
            "Ledger", call, ifc.STALE_REVISION,
            "there is no transaction to end; begin one and retry")
    return ifc.InterfaceRefused(
        "Ledger", call, ifc.SCHEMA_REFUSED,
        f"the store refused the write: {message}")


class _Unit:
    """The caller's transaction, or its own; a refusal rolls back to here.

    Success is reported only after COMMIT (or the savepoint's RELEASE) returned:
    a commit that fails is a refusal, never a silent success, because the row
    the caller thinks it wrote is not there. Every raw store error raised inside
    the unit is turned into a documented refusal with the thing that helps
    (`begin again`, `not writable`), so a row writer behaves like `append`.
    """

    def __init__(self, conn):
        self.conn = conn
        try:
            self.own = not conn.in_transaction
        except sqlite3.Error as exc:
            raise _store_refusal("append", exc) from None
        self.name = None

    def __enter__(self):
        if self.own:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise _store_refusal("append", exc) from None
        else:
            _UNIT_COUNTER[0] += 1
            self.name = "bvh_unit_%d" % _UNIT_COUNTER[0]
            try:
                self.conn.execute("SAVEPOINT %s" % self.name)
            except sqlite3.Error as exc:
                raise _store_refusal("append", exc) from None
        return self

    def __exit__(self, kind, exc, trace):
        if self.own:
            if exc is None:
                try:
                    self.conn.execute("COMMIT")
                except sqlite3.Error as error:
                    self._rollback()
                    raise _store_refusal("commit", error) from None
            else:
                self._rollback()
        elif self.name is not None:
            if exc is None:
                try:
                    self.conn.execute("RELEASE %s" % self.name)
                except sqlite3.Error as error:
                    self._rollback_nested()
                    raise _store_refusal("release", error) from None
            else:
                self._rollback_nested()
        if isinstance(exc, sqlite3.Error):
            raise _store_refusal("append", exc) from None
        return False

    def _rollback(self):
        try:
            self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _rollback_nested(self):
        try:
            self.conn.execute("ROLLBACK TO %s" % self.name)
            self.conn.execute("RELEASE %s" % self.name)
        except sqlite3.Error:
            pass


class Ledger:
    """LED-1 on `control.db`: one event per revision of an entity, appends only."""

    def __init__(self, path=None, conn=None):
        if conn is not None:
            self._conn = conn
            self.path = None
        elif path is not None:
            self._conn = schema.open_control(path, create=False)
            self.path = str(path)
        else:
            raise ValueError("a Ledger needs a path or a connection")

    @classmethod
    def create(cls, path, at=None):
        return cls(conn=schema.open_control(path, create=True, at=at))

    @classmethod
    def open(cls, path):
        return cls(conn=schema.open_control(path, create=False))

    def close(self):
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, trace):
        self.close()

    # -- the frozen surface ------------------------------------------------
    def connection(self):
        return self._conn

    def unit(self, conn, call=None):
        """The transaction unit, as a public name for the packages that write.

        `with store.unit(conn): ...` is one `BEGIN IMMEDIATE` when the caller has
        no transaction and a `SAVEPOINT` when it has one; a refusal or an error
        inside it is rolled back to that point (and a raw store error becomes a
        documented refusal). `store.unit(conn, call)` runs `call()` inside it and
        returns its result. The packages that write (`anchor`, `backup`, and the
        later `loop_state` and `state_commands`) share this one implementation
        rather than copying it.
        """
        if call is None:
            return _Unit(conn)
        with _Unit(conn):
            return call()

    def append(self, conn, event, expected_revision):
        if not isinstance(event, ifc.Event):
            _refuse("append", ifc.ARGUMENT_MISSING, "an Event is required")
        try:
            return self._append(conn, event, expected_revision)
        except sqlite3.Error as exc:
            raise _store_refusal("append", exc) from None

    def _append(self, conn, event, expected_revision):
        _check_event(event)
        _check_int("append", "expected_revision", expected_revision)
        if expected_revision is None:
            _refuse("append", ifc.ARGUMENT_MISSING,
                    "expected_revision is required (0 for a creation)")
        if event.kind not in schema.EVENT_KINDS:
            _refuse("append", ifc.ILLEGAL_TRANSITION,
                    f"{event.kind!r} is not an event kind")
        self._check_state(conn, event)
        if conn is None:
            _refuse("append", ifc.ARGUMENT_MISSING, "no connection")
        return self._insert(conn, event, expected_revision)

    def events(self, entity_type, entity_id):
        if not entity_type or not entity_id:
            _refuse("events", ifc.ARGUMENT_MISSING,
                    "events names its entity type and id")
        rows = self._conn.execute(
            "SELECT * FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq", (entity_type, entity_id)).fetchall()
        return [_event(row) for row in rows]

    # -- the state rule ----------------------------------------------------
    def current_revision(self, conn, entity_type, entity_id):
        row = conn.execute(
            "SELECT MAX(revision_after) FROM events "
            "WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id)).fetchone()
        return int(row[0]) if row[0] is not None else 0

    def current_state(self, conn, entity_type, entity_id):
        """The entity's state: its own row first, then its last state event."""
        if conn is not None:
            row_spec = STATE_ROWS.get(entity_type)
            if row_spec is not None:
                table, key, column = row_spec
                row = conn.execute(
                    "SELECT %s FROM %s WHERE %s=?" % (column, table, key),
                    (entity_id,)).fetchone()
                if row is not None:
                    return row[0]
            row = conn.execute(
                "SELECT state_to FROM events WHERE entity_type=? AND "
                "entity_id=? AND state_to IS NOT NULL ORDER BY seq DESC "
                "LIMIT 1", (entity_type, entity_id)).fetchone()
            if row is not None:
                return row[0]
        return None

    def _check_state(self, conn, event):
        """A step starts where the entity is; a creation starts at the initial."""
        if event.state_to is None:
            if event.state_from is not None:
                _refuse("append", ifc.ILLEGAL_TRANSITION,
                        "a state left with nowhere to go")
            return
        if event.entity_type not in schema.TRANSITIONS:
            _refuse("append", ifc.ILLEGAL_TRANSITION,
                    f"{event.entity_type!r} has no state table, so it has no "
                    f"state step")
        kind = event.entity_type
        if event.state_from is None:
            initial = INITIAL_STATES[kind]
            if event.state_to != initial:
                _refuse("append", ifc.ILLEGAL_TRANSITION,
                        f"a {kind} is created in {initial!r}, not "
                        f"{event.state_to!r}")
            return
        # the vocabulary first, so the answer does not depend on the store
        try:
            schema.check_transition(kind, event.state_from, event.state_to)
        except schema.StateRefused as exc:
            _refuse("append", ifc.ILLEGAL_TRANSITION, str(exc))
        current = self.current_state(conn, event.entity_type, event.entity_id)
        if current is None:
            _refuse("append", ifc.ILLEGAL_TRANSITION,
                    f"{kind} {event.entity_id!r} has no state to leave")
        if event.state_from != current:
            _refuse("append", ifc.ILLEGAL_TRANSITION,
                    f"{kind} {event.entity_id!r} is in {current!r}, not "
                    f"{event.state_from!r}")

    # -- the insert --------------------------------------------------------
    def _insert(self, conn, event, expected_revision, attempt=1):
        if conn.execute("SELECT 1 FROM events WHERE id=?",
                        (event.event_id,)).fetchone():
            _refuse("append", ifc.DUPLICATE_EVENT,
                    f"{event.event_id!r} is already in the log")
        if event.state_from is None and event.state_to is not None                 and self.current_revision(conn, event.entity_type,
                                          event.entity_id) > 0:
            # a creation happens once, whatever revision the caller passed: the
            # refusal is logged under the request before the revision is compared
            self._log_refusal(conn, event, "events_creation_twice")
            _refuse("append", ifc.DUPLICATE_EVENT,
                    f"events_creation_twice: {event.entity_type} "
                    f"{event.entity_id} already has an event, so this is not its "
                    f"creation")
        current = self.current_revision(conn, event.entity_type, event.entity_id)
        if expected_revision != current:
            _refuse("append", ifc.STALE_REVISION,
                    f"expected {expected_revision}, current {current} for "
                    f"{event.entity_type} {event.entity_id}")
        tail = conn.execute("SELECT seq, chain_hash FROM events "
                            "ORDER BY seq DESC LIMIT 1").fetchone()
        seq = (int(tail[0]) + 1) if tail is not None else 1
        prev = tail[1] if tail is not None else None
        payload = _payload_text(event.payload)
        values = {"id": event.event_id, "seq": seq, "at": event.at,
                  "kind": event.kind, "entity_type": event.entity_type,
                  "entity_id": event.entity_id, "actor": event.actor,
                  "actor_role": event.actor_role,
                  "ticket_key": event.ticket_key, "run_id": event.run_id,
                  "state_from": event.state_from, "state_to": event.state_to,
                  "revision_before": current, "revision_after": current + 1,
                  "evidence_hash": event.evidence_hash,
                  "sha256": event.sha256,
                  "register_revision": event.register_revision,
                  "payload": payload, "prev_hash": prev}
        values["chain_hash"] = chain_hash(prev, values)
        marks = ", ".join("?" for _ in INSERT_COLUMNS)
        try:
            conn.execute("INSERT INTO events(%s) VALUES(%s)"
                         % (", ".join(INSERT_COLUMNS), marks),
                         tuple(values[name] for name in INSERT_COLUMNS))
        except sqlite3.IntegrityError as exc:
            return self._insert_refused(conn, event, expected_revision, exc,
                                        values, attempt)
        # the row that is there is the row that was hashed
        row = conn.execute("SELECT * FROM events WHERE id=?",
                           (event.event_id,)).fetchone()
        stored = {name: row[name] for name in INSERT_COLUMNS}
        if stored["chain_hash"] != chain_hash(row["prev_hash"], stored):
            _refuse("append", ifc.SCHEMA_REFUSED,
                    f"event {event.event_id!r} does not recompute after the "
                    f"insert: the stored value is not the hashed one")
        return _event(row)

    def _insert_refused(self, conn, event, expected_revision, exc, values,
                        attempt):
        """Turn one constraint refusal into the typed answer it stands for."""
        message = str(exc)
        if "events_creation_twice" in message:
            self._log_refusal(conn, event, "events_creation_twice")
            _refuse("append", ifc.DUPLICATE_EVENT,
                    f"events_creation_twice: {event.entity_type} "
                    f"{event.entity_id} already has an event, so this is not its "
                    f"creation")
        if conn.execute("SELECT 1 FROM events WHERE id=?",
                        (event.event_id,)).fetchone():
            _refuse("append", ifc.DUPLICATE_EVENT,
                    f"{event.event_id!r} is already in the log")
        if conn.execute("SELECT 1 FROM events WHERE entity_type=? AND "
                        "entity_id=? AND revision_after=?",
                        (event.entity_type, event.entity_id,
                         values["revision_after"])).fetchone():
            _refuse("append", ifc.STALE_REVISION,
                    f"{event.entity_type} {event.entity_id} is already at "
                    f"revision {values['revision_after']}; the log moved under "
                    f"this append")
        if conn.execute("SELECT 1 FROM events WHERE seq=?",
                        (values["seq"],)).fetchone() and attempt < _SEQ_RETRIES:
            return self._insert(conn, event, expected_revision,
                                attempt=attempt + 1)
        _refuse("append", ifc.ARGUMENT_MISSING,
                f"the store refused this event: {message}")

    def _log_refusal(self, conn, event, code):
        """A refused creation is a row under the request, never under the ticket."""
        request_id = None
        if isinstance(event.payload, dict):
            request_id = event.payload.get("request_id")
        entity_id = request_id if isinstance(request_id, str) and request_id \
            else "unattributed"
        made = ifc.Event(
            event_id="refusal:%s:%s" % (event.event_id, entity_id),
            kind="refusal", entity_type="request", entity_id=entity_id,
            at=event.at or "",
            payload={"code": code, "request_id": request_id,
                     "attempted_event_id": event.event_id,
                     "attempted_ticket": event.ticket_key,
                     "attempted_entity": "%s %s" % (event.entity_type,
                                                    event.entity_id)})
        try:
            self.append(conn, made,
                        self.current_revision(conn, "request", entity_id))
        except (ifc.InterfaceRefused, sqlite3.IntegrityError):
            pass

    # -- the chain ---------------------------------------------------------
    def chain_head(self, conn):
        row = conn.execute("SELECT seq, chain_hash FROM events "
                           "ORDER BY seq DESC LIMIT 1").fetchone()
        return (int(row[0]), row[1]) if row is not None else (0, EMPTY_HEAD)

    def recompute_chain(self, conn, upto_seq, strict=True):
        """The head recomputed from the rows themselves, up to `upto_seq`."""
        head = EMPTY_HEAD
        for row in conn.execute("SELECT * FROM events WHERE seq <= ? "
                                "ORDER BY seq", (int(upto_seq),)):
            values = {name: row[name] for name in INSERT_COLUMNS}
            expected = chain_hash(row["prev_hash"], values)
            if strict and row["chain_hash"] != expected:
                raise ifc.InterfaceRefused(
                    "Ledger", "recompute_chain", ifc.SCHEMA_REFUSED,
                    f"event {row['id']!r} does not recompute: stored "
                    f"{row['chain_hash']}, recomputed {expected}")
            if strict and row["seq"] > 1 and row["prev_hash"] != head:
                raise ifc.InterfaceRefused(
                    "Ledger", "recompute_chain", ifc.SCHEMA_REFUSED,
                    f"event {row['id']!r} does not link to its predecessor")
            head = row["chain_hash"] if not strict else expected
        return head

    def verify_chain(self, conn, upto_seq=None):
        seq = upto_seq if upto_seq is not None else self.chain_head(conn)[0]
        head = self.recompute_chain(conn, seq)
        stored = conn.execute("SELECT chain_hash FROM events WHERE seq=?",
                              (int(seq),)).fetchone() if seq else None
        if stored is not None and stored[0] != head:
            raise ifc.InterfaceRefused(
                "Ledger", "verify_chain", ifc.SCHEMA_REFUSED,
                f"the head at seq {seq} is {stored[0]}, recomputed {head}")
        return True

    # -- shared plumbing for the writers -----------------------------------
    def _row(self, conn, table, key_column, key):
        return conn.execute("SELECT * FROM %s WHERE %s=?" % (table, key_column),
                            (key,)).fetchone()

    def _mirror(self, conn, table, key_column, key, state, revision, at,
                column="state"):
        conn.execute("UPDATE %s SET %s=?, revision=?, updated_at=? "
                     "WHERE %s=?" % (table, column, key_column),
                     (state, revision, at, key))

    @staticmethod
    def _event_id(kind, entity, action, revision=None):
        parts = [kind, entity, action] + ([str(revision)]
                                          if revision is not None else [])
        return ":".join(parts)

    def _step(self, conn, kind, entity, state_from, state_to, expected,
              event_id, at="", **extra):
        return self.append(conn, ifc.Event(
            event_id=event_id, kind="state", entity_type=kind,
            entity_id=entity, at=at, state_from=state_from, state_to=state_to,
            **extra), expected)

    # -- tickets, missions, runs, attempts, plans --------------------------
    def create_ticket(self, conn, key, title, mission_id=None,
                      state="PLAN_DRAFT", at=""):
        at = _clock(at)
        _check_text("create_ticket", "key", key, required=True)
        _check_text("create_ticket", "title", title, required=True)
        # the one ticket-key rule (core/ticket_key.py): the closure reads a
        # ticket by the same shape, so a key the store writes is one it can judge
        import ticket_key
        ticket_key.check(key, "create_ticket",
                         lambda call, code, detail: _refuse(call, code, detail))
        with _Unit(conn):
            if self._row(conn, "tickets", "key", key) is not None:
                _refuse("create_ticket", ifc.DUPLICATE_EVENT,
                        f"ticket {key!r} already exists; a creation happens once")
            conn.execute(
                "INSERT INTO tickets(key, mission_id, title, state, revision, "
                "opened_at, updated_at) VALUES(?, ?, ?, ?, 0, ?, ?)",
                (key, mission_id, title, state, at, at))
            made = self._step(conn, "ticket", key, None, state, 0,
                              self._event_id("ticket", key, "create", 1),
                              at=at, ticket_key=key)
            self._mirror(conn, "tickets", "key", key, state,
                         made.revision_after, at)
            return made

    def advance_ticket(self, conn, key, state, expected_revision, at="",
                       actor=None, actor_role=None):
        at = _clock(at)
        _check_int("advance_ticket", "expected_revision", expected_revision)
        with _Unit(conn):
            row = self._row(conn, "tickets", "key", key)
            if row is None:
                _refuse("advance_ticket", ifc.ARGUMENT_MISSING,
                        f"no ticket {key!r}")
            made = self._step(
                conn, "ticket", key, row["state"], state, expected_revision,
                self._event_id("ticket", key, state, expected_revision + 1),
                at=at, actor=actor, actor_role=actor_role, ticket_key=key)
            self._mirror(conn, "tickets", "key", key, state,
                         made.revision_after, at)
            return made

    def create_mission(self, conn, mission_id, name, at=""):
        at = _clock(at)
        _check_text("create_mission", "mission", mission_id, required=True)
        _check_text("create_mission", "name", name, required=True)
        with _Unit(conn):
            if self._row(conn, "missions", "id", mission_id) is not None:
                _refuse("create_mission", ifc.DUPLICATE_EVENT,
                        f"mission {mission_id!r} already exists")
            conn.execute(
                "INSERT INTO missions(id, name, state, revision, created_at, "
                "updated_at) VALUES(?, ?, 'CREATED', 0, ?, ?)",
                (mission_id, name, at, at))
            made = self._step(
                conn, "mission", mission_id, None, "CREATED", 0,
                self._event_id("mission", mission_id, "create", 1), at=at)
            self._mirror(conn, "missions", "id", mission_id, "CREATED",
                         made.revision_after, at)
            return made

    def advance_mission(self, conn, mission_id, state, expected_revision,
                        at=""):
        at = _clock(at)
        _check_int("advance_mission", "expected_revision", expected_revision)
        with _Unit(conn):
            row = self._row(conn, "missions", "id", mission_id)
            if row is None:
                _refuse("advance_mission", ifc.ARGUMENT_MISSING,
                        f"no mission {mission_id!r}")
            made = self._step(
                conn, "mission", mission_id, row["state"], state,
                expected_revision,
                self._event_id("mission", mission_id, state,
                               expected_revision + 1), at=at)
            self._mirror(conn, "missions", "id", mission_id, state,
                         made.revision_after, at)
            return made

    def open_run(self, conn, run_id, ticket_key, attempt_no=1, at=""):
        at = _clock(at)
        _check_text("open_run", "run", run_id, required=True)
        _check_text("open_run", "ticket", ticket_key, required=True)
        with _Unit(conn):
            if self._row(conn, "runs", "id", run_id) is not None:
                _refuse("open_run", ifc.DUPLICATE_EVENT,
                        f"run {run_id!r} already exists")
            if self._row(conn, "tickets", "key", ticket_key) is None:
                _refuse("open_run", ifc.ARGUMENT_MISSING,
                        f"no ticket {ticket_key!r} to run under")
            if conn.execute("SELECT 1 FROM runs WHERE ticket_key=? AND "
                            "attempt_no=?", (ticket_key, attempt_no)).fetchone():
                _refuse("open_run", ifc.DUPLICATE_EVENT,
                        f"ticket {ticket_key!r} already has attempt "
                        f"{attempt_no}")
            conn.execute(
                "INSERT INTO runs(id, ticket_key, attempt_no, state, revision, "
                "created_at) VALUES(?, ?, ?, 'CREATED', 0, ?)",
                (run_id, ticket_key, attempt_no, at))
            made = self._step(
                conn, "run", run_id, None, "CREATED", 0,
                self._event_id("run", run_id, "create", 1), at=at,
                ticket_key=ticket_key)
            conn.execute("UPDATE runs SET revision=? WHERE id=?",
                         (made.revision_after, run_id))
            return made

    def advance_run(self, conn, run_id, state, expected_revision, at="",
                    reason=None):
        at = _clock(at)
        _check_int("advance_run", "expected_revision", expected_revision)
        with _Unit(conn):
            row = self._row(conn, "runs", "id", run_id)
            if row is None:
                _refuse("advance_run", ifc.ARGUMENT_MISSING,
                        f"no run {run_id!r}")
            made = self._step(
                conn, "run", run_id, row["state"], state, expected_revision,
                self._event_id("run", run_id, state, expected_revision + 1),
                at=at, ticket_key=row["ticket_key"],
                payload={"reason": reason} if reason else {})
            conn.execute("UPDATE runs SET state=?, revision=?, ended_at=? "
                         "WHERE id=?",
                         (state, made.revision_after,
                          at if state in schema.TERMINAL["run"] else None,
                          run_id))
            return made

    def bind_run(self, conn, run_id, session_id, branch, expected_revision,
                 at=""):
        """Bind a run to its session and its ticket's branch (S6-A review 2, B4).

        One place writes the two facts a close reads: `runs.session_id` and
        `tickets.branch`. The dispatch (S7a-B) calls this when it binds a session
        to a run; no caller supplies either column by raw SQL.

        A run is bound once. The same session and branch again is the same fact
        and is answered with the run as it stands; a **different** session or
        branch on a run that already has one is `illegal_transition` — a run that
        moved to another session is another run, and a branch that moved under a
        run would make every closure record issued for it a lie. The session is
        compared without case and without surrounding space, the way the lease
        store compares a session; the branch is compared exactly, as git spells
        it. `expected_revision` is the run's, compared inside the unit.
        """
        at = _clock(at)
        _check_text("bind_run", "run", run_id, required=True)
        _check_text("bind_run", "session", session_id, required=True)
        _check_text("bind_run", "branch", branch, required=True)
        _check_int("bind_run", "expected_revision", expected_revision)
        if not branch.strip():
            _refuse("bind_run", ifc.ARGUMENT_MISSING,
                    "a branch is a name, not empty text")
        with _Unit(conn):
            row = self._row(conn, "runs", "id", run_id)
            if row is None:
                _refuse("bind_run", ifc.ARGUMENT_MISSING, f"no run {run_id!r}")
            ticket = self._row(conn, "tickets", "key", row["ticket_key"])
            if ticket is None:
                _refuse("bind_run", ifc.ARGUMENT_MISSING,
                        f"run {run_id!r} has no ticket to bind")
            held_session = (row["session_id"] or "").strip()
            held_branch = (ticket["branch"] or "").strip()
            if held_session and held_session.casefold() != session_id.strip().casefold():
                _refuse("bind_run", ifc.ILLEGAL_TRANSITION,
                        f"run {run_id!r} is bound to session {held_session!r}, "
                        f"not {session_id!r}: a run that moved is another run")
            if held_branch and held_branch != branch:
                _refuse("bind_run", ifc.ILLEGAL_TRANSITION,
                        f"run {run_id!r} is bound to branch {held_branch!r}, "
                        f"not {branch!r}")
            current = self.current_revision(conn, "run", run_id)
            if expected_revision != current:
                _refuse("bind_run", ifc.STALE_REVISION,
                        f"expected {expected_revision}, current {current} for "
                        f"run {run_id}")
            if held_session and held_branch:
                return self._row(conn, "runs", "id", run_id)
            conn.execute("UPDATE runs SET session_id=? WHERE id=?",
                         (session_id.strip(), run_id))
            conn.execute("UPDATE tickets SET branch=? WHERE key=?",
                         (branch, row["ticket_key"]))
            self.append(conn, ifc.Event(
                event_id=self._event_id("run", run_id, "bind", current + 1),
                kind="note", entity_type="run", entity_id=run_id, at=at,
                ticket_key=row["ticket_key"],
                payload={"session_id": session_id.strip(), "branch": branch}),
                current)
            return self._row(conn, "runs", "id", run_id)

    def record_pr(self, conn, ticket, number, at="",
                  was_closed_unmerged=False):
        """Record the ticket's own pull request: the one writer of `tickets.pr_number`.

        A ticket's PR is a fact about the ticket (CLO-1): the receipts stage finds
        the open PR while the lane runs and records it here, so a later tick can
        read it back after the merge, when the host no longer lists it as open.

        A number is kept **once**: naming the same number again is the same fact
        and writes nothing, and a different number needs the host's proof that the
        recorded PR is **closed and not merged** — the caller reads the host and
        passes `was_closed_unmerged=True`, and without it the replacement is
        `illegal_transition`. A merged PR's number is never replaced: a ticket's
        closure binds to the PR that landed. A proven replacement keeps both
        numbers in the event trail (`pr_number` and `replaces`).
        """
        at = _clock(at)
        _check_text("record_pr", "ticket", ticket, required=True)
        _check_int("record_pr", "number", number)
        if isinstance(number, bool) or int(number) <= 0:
            _refuse("record_pr", ifc.ARGUMENT_MISSING,
                    "a pull request number is a positive whole number")
        number = int(number)
        if not isinstance(was_closed_unmerged, bool):
            _refuse("record_pr", ifc.ARGUMENT_MISSING,
                    "was_closed_unmerged is the host's proven answer, True or False")
        with _Unit(conn):
            row = self._row(conn, "tickets", "key", ticket)
            if row is None:
                _refuse("record_pr", ifc.ARGUMENT_MISSING,
                        f"no ticket {ticket!r}")
            held = row["pr_number"]
            replaced = None
            if held is not None:
                if int(held) == number:
                    return row
                if was_closed_unmerged is not True:
                    _refuse("record_pr", ifc.ILLEGAL_TRANSITION,
                            f"ticket {ticket!r} names PR {int(held)}, not {number}: "
                            f"a replacement needs the host's proof that the "
                            f"recorded PR is closed and not merged")
                replaced = int(held)
            conn.execute("UPDATE tickets SET pr_number=? WHERE key=?", (number, ticket))
            current = self.current_revision(conn, "ticket", ticket)
            payload = {"pr_number": number, "source": "code_host"}
            if replaced is not None:
                payload["replaces"] = replaced
                payload["why"] = "the recorded PR was closed and not merged"
            self.append(conn, ifc.Event(
                event_id=self._event_id("ticket", ticket, "pr", current + 1),
                kind="note", entity_type="ticket", entity_id=ticket, at=at,
                ticket_key=ticket, payload=payload), current)
            return self._row(conn, "tickets", "key", ticket)

    def record_attempt(self, conn, attempt_id, run_id, seq, state, at="",
                       reason=None):
        at = _clock(at)
        _check_text("record_attempt", "attempt", attempt_id, required=True)
        _check_text("record_attempt", "run", run_id, required=True)
        _check_int("record_attempt", "seq", seq)
        with _Unit(conn):
            conn.execute(
                "INSERT INTO attempts(id, run_id, seq, state, revision, reason, "
                "at) VALUES(?, ?, ?, ?, 0, ?, ?)",
                (attempt_id, run_id, seq, state, reason, at))
            made = self._step(
                conn, "attempt", attempt_id, None, state, 0,
                self._event_id("attempt", attempt_id, "create", 1), at=at,
                run_id=run_id,
                payload={"reason": reason} if reason else {})
            conn.execute("UPDATE attempts SET revision=? WHERE id=?",
                         (made.revision_after, attempt_id))
            return made

    def advance_attempt(self, conn, attempt_id, state, expected_revision,
                        at="", reason=None):
        at = _clock(at)
        _check_int("advance_attempt", "expected_revision", expected_revision)
        with _Unit(conn):
            row = self._row(conn, "attempts", "id", attempt_id)
            if row is None:
                _refuse("advance_attempt", ifc.ARGUMENT_MISSING,
                        f"no attempt {attempt_id!r}")
            made = self._step(
                conn, "attempt", attempt_id, row["state"], state,
                expected_revision,
                self._event_id("attempt", attempt_id, state,
                               expected_revision + 1), at=at,
                run_id=row["run_id"],
                payload={"reason": reason} if reason else {})
            conn.execute("UPDATE attempts SET state=?, revision=? WHERE id=?",
                         (state, made.revision_after, attempt_id))
            return made

    def record_plan(self, conn, plan_id, ticket_key, locator, digest,
                    state="DRAFT", digest_source="read_back",
                    owner_source_id=None, at=""):
        at = _clock(at)
        _check_text("record_plan", "plan", plan_id, required=True)
        _check_text("record_plan", "ticket", ticket_key, required=True)
        _check_text("record_plan", "locator", locator, required=True)
        _check_text("record_plan", "digest", digest, required=True)
        if state not in schema.PLAN_STATES:
            _refuse("record_plan", ifc.ILLEGAL_TRANSITION,
                    f"{state!r} is not a plan state")
        _check_text("record_plan", "digest_source", digest_source)
        _check_text("record_plan", "owner_source_id", owner_source_id)
        if owner_source_id is not None and not owner_source_id.strip():
            _refuse("record_plan", ifc.ARGUMENT_MISSING,
                    "an owner source of only whitespace is no source")
        if digest_source in OWNER_PLAN_SOURCES and not owner_source_id:
            _refuse("record_plan", ifc.ARGUMENT_MISSING,
                    "an owner-authored plan is used as-is, with no council, so "
                    "it carries the owner source it came from (PLN-2)")
        walk = state_path("plan", INITIAL_STATES["plan"], state)
        if walk is None:
            _refuse("record_plan", ifc.ILLEGAL_TRANSITION,
                    f"a plan has no legal path to {state!r}")
        with _Unit(conn):
            if self._row(conn, "tickets", "key", ticket_key) is None:
                _refuse("record_plan", ifc.ARGUMENT_MISSING,
                        f"no ticket {ticket_key!r} for this plan")
            if conn.execute("SELECT 1 FROM plans WHERE ticket_key=? AND "
                            "digest=?", (ticket_key, digest)).fetchone():
                _refuse("record_plan", ifc.DUPLICATE_EVENT,
                        f"ticket {ticket_key!r} already has a plan with this "
                        f"digest")
            conn.execute(
                "INSERT INTO plans(id, ticket_key, locator, digest, "
                "digest_source, state, published_at, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (plan_id, ticket_key, locator, digest, digest_source,
                 INITIAL_STATES["plan"],
                 at if INITIAL_STATES["plan"] != "DRAFT" else None, at))
            made = self._step(
                conn, "plan", plan_id, None, INITIAL_STATES["plan"], 0,
                self._event_id("plan", plan_id, "create", 1), at=at,
                ticket_key=ticket_key, evidence_hash=digest,
                payload={"locator": locator, "digest_source": digest_source,
                         "owner_source_id": owner_source_id})
            revision = made.revision_after
            previous = INITIAL_STATES["plan"]
            published = None
            for step in walk[1:]:
                made = self._step(
                    conn, "plan", plan_id, previous, step, revision,
                    self._event_id("plan", plan_id, step, revision + 1),
                    at=at, ticket_key=ticket_key, evidence_hash=digest)
                revision = made.revision_after
                previous = step
                if step == "PUBLISHED":
                    published = at
                kept = published or conn.execute(
                    "SELECT published_at FROM plans WHERE id=?",
                    (plan_id,)).fetchone()[0]
                conn.execute("UPDATE plans SET state=?, published_at=?, "
                             "verified_at=? WHERE id=?",
                             (step, kept,
                              at if step == "VERIFIED" else None, plan_id))
            return made

    def advance_plan(self, conn, plan_id, state, expected_revision, at="",
                     locator=None):
        """Move one plan to `state`; a locator is accepted only to PUBLISHED.

        A plan row's locator is where the plan lives **now**. A drafted plan is
        published somewhere the drafter did not know (a comment id the tracker
        mints), and one plan is one row (`UNIQUE (ticket_key, digest)`), so the
        step that publishes it is the one step that can set the locator — in
        the same statement as the state, so no row is ever PUBLISHED at one
        place and VERIFIED at another. `None` leaves the locator as it was; a
        later step that carries one is refused (the lead's ruling of
        2026-12-24: no UPDATE of `plans` outside this module).
        """
        at = _clock(at)
        _check_int("advance_plan", "expected_revision", expected_revision)
        if locator is not None:
            _check_text("advance_plan", "locator", locator, required=True)
            if state != "PUBLISHED":
                _refuse("advance_plan", ifc.ILLEGAL_TRANSITION,
                        f"a locator moves only on the step to PUBLISHED, not to "
                        f"{state!r}: it is where the plan was published")
        with _Unit(conn):
            row = self._row(conn, "plans", "id", plan_id)
            if row is None:
                _refuse("advance_plan", ifc.ARGUMENT_MISSING,
                        f"no plan {plan_id!r}")
            made = self._step(
                conn, "plan", plan_id, row["state"], state, expected_revision,
                self._event_id("plan", plan_id, state, expected_revision + 1),
                at=at, ticket_key=row["ticket_key"],
                evidence_hash=row["digest"])
            published = at if state == "PUBLISHED" else row["published_at"]
            conn.execute("UPDATE plans SET state=?, published_at=?, "
                         "verified_at=?, locator=COALESCE(?, locator) "
                         "WHERE id=?",
                         (state, published,
                          at if state == "VERIFIED" else row["verified_at"],
                          locator, plan_id))
            return made

    def plan_digest(self, conn, ticket_key):
        """The digest of the ticket's approved plan, for `check_plan` (S5).

        "Approved" is PLN-2's (`design/HARNESS_V3_PLAN.md:189`): an existing
        **owner-authored** plan is used as-is, with no plan council, but only
        with its recorded owner source; any other plan is approved only when the
        council's **latest round for exactly this artifact hash** is PASS, so a
        later FAIL withdraws the approval. The newest VERIFIED plan decides: a
        draft, a published-but-unverified plan and a superseded one are not
        candidates, and a newer VERIFIED plan that is not approved leaves the
        ticket with no approved plan rather than falling back to an older one.
        """
        row = conn.execute(
            "SELECT * FROM plans WHERE ticket_key=? AND state = 'VERIFIED' "
            "ORDER BY rowid DESC LIMIT 1", (ticket_key,)).fetchone()
        if row is None:
            return None
        source = self._plan_facts(conn, row["id"])
        if row["digest_source"] in OWNER_PLAN_SOURCES:
            return row["digest"] if source.get("owner_source_id") else None
        latest = conn.execute(
            "SELECT verdict, reviewer_count FROM plan_rounds WHERE plan_id=? "
            "AND artifact_hash=? ORDER BY round_no DESC LIMIT 1",
            (row["id"], row["digest"])).fetchone()
        if latest is None:
            return None
        # only a PASS needs reviewers; a later FAIL or NOT CONVERGED withdraws
        # the approval whatever its count
        if latest[0] == "PASS" and latest[1]:
            return row["digest"]
        return None

    def plan_approved(self, conn, ticket_key, digest):
        """Whether *this digest* is approved for the ticket (PLN-2's two ways).

        Asked for the digest, never for "the newest row": an owner-authored
        plan is approved by its recorded owner source, and any other plan only
        by the council's latest round **for exactly this artifact** being PASS.
        A, B, A is therefore approved again when A was: the question is about
        the artifact, not about which row came last.
        """
        _check_text("plan_approved", "ticket", ticket_key, required=True)
        _check_text("plan_approved", "digest", digest, required=True)
        rows = conn.execute(
            "SELECT * FROM plans WHERE ticket_key=? AND digest=? ORDER BY rowid "
            "DESC", (ticket_key, digest)).fetchall()
        if not rows:
            return False
        ones = {row["id"] for row in rows}
        for row in rows:
            if row["digest_source"] in OWNER_PLAN_SOURCES:
                source = self._plan_facts(conn, row["id"])
                if source.get("owner_source_id"):
                    return True
        for plan_id in ones:
            latest = conn.execute(
                "SELECT verdict, reviewer_count FROM plan_rounds WHERE "
                "plan_id=? AND artifact_hash=? ORDER BY round_no DESC LIMIT 1",
                (plan_id, digest)).fetchone()
            if latest is not None and latest[0] == "PASS" and latest[1]:
                return True
        # the owner's own act names the ticket and the digest (the same line
        # that is the go for a generated plan): it approves *that* artifact,
        # whoever wrote the text
        for row in conn.execute(
                "SELECT text FROM rulings WHERE author_kind='owner'").fetchall():
            match = _OWNER_LINE.search(row[0] or "")
            if match is not None and match.group(1) == ticket_key and \
                    match.group(2) == digest:
                return True
        return False

    @staticmethod
    def _plan_facts(conn, plan_id):
        """What the plan's creation event recorded: its source and owner id."""
        row = conn.execute(
            "SELECT payload FROM events WHERE entity_type='plan' AND "
            "entity_id=? AND state_from IS NULL ORDER BY seq LIMIT 1",
            (plan_id,)).fetchone()
        if row is None:
            return {}
        try:
            return json.loads(row[0] or "{}")
        except ValueError:
            return {}

    def record_plan_round(self, conn, round_id, plan_id, round_no, artifact_hash,
                          verdict, reviewer_count, at=""):
        at = _clock(at)
        _check_text("record_plan_round", "round", round_id, required=True)
        _check_text("record_plan_round", "plan", plan_id, required=True)
        _check_text("record_plan_round", "artifact", artifact_hash,
                    required=True)
        _check_int("record_plan_round", "round_no", round_no)
        if verdict not in schema.COUNCIL_VERDICTS:
            _refuse("record_plan_round", ifc.ILLEGAL_TRANSITION,
                    f"{verdict!r} is not a council verdict; known: "
                    f"{list(schema.COUNCIL_VERDICTS)}")
        _check_int("record_plan_round", "reviewer_count", reviewer_count)
        if verdict == "PASS" and not reviewer_count:
            _refuse("record_plan_round", ifc.ARGUMENT_MISSING,
                    "a PASS with no reviewer is nobody's verdict")
        _check_int("record_plan_round", "reviewer_count", reviewer_count)
        with _Unit(conn):
            conn.execute(
                "INSERT INTO plan_rounds(id, plan_id, round_no, artifact_hash, "
                "verdict, reviewer_count, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (round_id, plan_id, round_no, artifact_hash, verdict,
                 reviewer_count, at))
            return self.append(conn, ifc.Event(
                event_id=self._event_id("plan_round", round_id, "create", 1),
                kind="decision", entity_type="plan_round",
                entity_id=round_id, at=at, evidence_hash=artifact_hash,
                payload={"plan_id": plan_id, "verdict": verdict,
                         "round_no": round_no,
                         "artifact_hash": artifact_hash,
                         "reviewer_count": reviewer_count}), 0)

    # -- the G0 manifest (AUT-2) -------------------------------------------
    def import_manifest(self, conn, host, repo, ref, sha, pusher=None, at="",
                        manifest_path=MANIFEST_PATH, manifest_id=None):
        at = _clock(at)
        """Read the manifest at the pinned revision and record what it holds.

        The pin is the commit: a 40-hex sha, never a branch name. The twelve
        scope ids are the plan's twelve and each text is hashed with the
        canonical hash (CRLF and LF agree) and compared with the hash the blob
        declares. `g0_manifest` has room for the counts only, so the per-scope
        hashes are stored in the import **event's payload** and read back with
        `manifest_scopes` — the reader P07 checks a scope against. A second
        import of the same blob is a no-op (`created=False`); the same pin with
        other content is refused.
        """
        _check_text("import_manifest", "repo", repo, required=True)
        _check_text("import_manifest", "ref", ref, required=True)
        _check_text("import_manifest", "sha", sha, required=True)
        if _SHA.match(sha) is None:
            _refuse("import_manifest", ifc.ARGUMENT_MISSING,
                    f"{sha!r} is not a 40-hex commit sha; a branch name is not "
                    f"a pin")
        if pusher is not None:
            _check_text("import_manifest", "pusher", pusher)
            if not pusher.strip():
                pusher = None
        raw = host.read_blob(sha, manifest_path)
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, AttributeError) as exc:
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"the manifest at {sha} is not JSON: {exc}")
        if not isinstance(manifest, dict):
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    "the manifest is not an object")
        entries = manifest.get("scopes")
        if not isinstance(entries, list) \
                or len(entries) != len(MANIFEST_SCOPE_IDS):
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"the blob holds "
                    f"{len(entries) if isinstance(entries, list) else 0} scopes, "
                    f"not {len(MANIFEST_SCOPE_IDS)}")
        rulings = {}
        for section in ("rulings", "defaults"):
            found = manifest.get(section) or {}
            if not isinstance(found, dict):
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"the manifest's {section} is not a mapping")
            rulings.update(found)
        ruling_hashes = {}
        for ruling_id, text in rulings.items():
            if type(ruling_id) is not str or type(text) is not str:
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"a ruling is not an id and a text: {ruling_id!r}")
            if _has_surrogate(ruling_id) or _has_surrogate(text):
                _refuse("import_manifest", ifc.ARGUMENT_MISSING,
                        f"ruling {ruling_id!r} holds a lone surrogate")
            ruling_hashes[ruling_id] = text_hash(text)
        if len(rulings) != MANIFEST_RULING_COUNT:
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"the blob holds {len(rulings)} rulings and defaults, not "
                    f"{MANIFEST_RULING_COUNT}")
        digests = {}
        files = set()
        paths = {}
        for entry in entries:
            if not isinstance(entry, dict) \
                    or type(entry.get("id")) is not str \
                    or type(entry.get("file")) is not str \
                    or type(entry.get("sha256")) is not str:
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"a scope entry is incomplete: {entry!r}")
            if entry["file"] in files:
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"two scopes name one file: {entry['file']!r}")
            files.add(entry["file"])
            text = host.read_blob(sha, entry["file"])
            got = text_hash(text)
            if got != entry["sha256"]:
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"scope {entry['id']} does not match its declared hash: "
                        f"{got} != {entry['sha256']}")
            if entry["id"] not in MANIFEST_SCOPE_IDS:
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"{entry['id']!r} is not one of the plan's twelve "
                        f"scopes {list(MANIFEST_SCOPE_IDS)}")
            digests[entry["id"]] = got
            paths[entry["id"]] = entry["file"]
        missing = sorted(set(MANIFEST_SCOPE_IDS) - set(digests))
        if missing:
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"the plan's scopes {missing} are missing from the blob")
        with _Unit(conn):
            pin = conn.execute("SELECT * FROM g0_manifest ORDER BY rowid LIMIT 1"
                               ).fetchone()
            # the same commit under another ref -- or the repository's other
            # case (M-9) -- is a repeat of that commit: a 40-hex sha names one
            # commit, and the repository is the one compared below, without case
            existing = conn.execute(
                "SELECT id FROM g0_manifest WHERE sha=?", (sha,)).fetchone()
            if pin is not None:
                # AUT-2 (R21, design/HARNESS_V3_PLAN.md:162): the manifest that
                # counts is the one blob at the repo, ref and SHA the code host
                # recorded; a later commit that replaces a scope text together
                # with its hash is not that blob and approves nothing.
                if str(repo).casefold() != str(pin["repo"]).casefold():
                    _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                            f"another repo {repo!r} is not the pin "
                            f"({pin['repo']!r} at {pin['sha']}); a repo of its "
                            f"own needs its own approval, which P07 does not "
                            f"have yet")
                pinned = self.manifest_scopes(conn, pin["id"])
                pinned_rulings = self.manifest_rulings(conn, pin["id"])
                if existing is not None:
                    recorded_rulings = self.manifest_rulings(conn, existing["id"])
                    if not recorded_rulings:
                        # an import from before the hashes were stored: the same
                        # commit again fills them in, with its scopes unchanged
                        if self.manifest_scopes(conn, existing["id"]) != digests:
                            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                                    f"the pin {repo}@{sha} is already recorded "
                                    f"with other scopes")
                        self.append(conn, ifc.Event(
                            event_id=self._event_id("manifest", existing["id"],
                                                    "rulings", self.current_revision(
                                                        conn, "manifest",
                                                        existing["id"]) + 1),
                            kind="import", entity_type="manifest",
                            entity_id=existing["id"], at=at,
                            payload={"repo": repo, "ref": ref, "sha": sha,
                                     "scopes": digests, "files": paths,
                                     "rulings": sorted(rulings),
                                     "ruling_hashes": ruling_hashes,
                                     "filled_in": True}),
                            self.current_revision(conn, "manifest",
                                                  existing["id"]))
                        return ManifestImport(
                            existing["id"], repo, ref, sha, len(digests),
                            len(rulings), digests, tuple(sorted(rulings)),
                            pusher is not None, False)
                    if self.manifest_scopes(conn, existing["id"]) == digests \
                            and recorded_rulings == ruling_hashes:
                        return ManifestImport(
                            existing["id"], repo, ref, sha, len(digests),
                            len(rulings), digests, tuple(sorted(rulings)),
                            pusher is not None, False)
                    _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                            f"the pin {repo}@{sha} is already recorded with "
                            f"other content")
                if pinned != digests:
                    _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                            f"a later revision {sha} would replace the pinned "
                            f"scopes of {pin['sha']}; that is an approval, and "
                            f"no approval path exists yet (P07)")
                if pinned_rulings != ruling_hashes:
                    changed = sorted(set(pinned_rulings.items())
                                     ^ set(ruling_hashes.items()))
                    _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                            f"a later revision {sha} would replace the pinned "
                            f"owner rulings of {pin['sha']} "
                            f"({changed[:3]}); that is an approval, and no "
                            f"approval path exists yet (P07)")
            # the full sha, so two revisions never share an id
            manifest_id = manifest_id or "g0-" + sha
            conn.execute(
                "INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                "scope_count, ruling_count, imported_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (manifest_id, repo, ref, sha, pusher, len(digests),
                 len(rulings), at))
            self.append(conn, ifc.Event(
                event_id=self._event_id("manifest", manifest_id, "import", 1),
                kind="import", entity_type="manifest", entity_id=manifest_id,
                at=at, payload={"repo": repo, "ref": ref, "sha": sha,
                                "scopes": digests, "files": paths,
                                "scope_count": len(digests),
                                "ruling_count": len(rulings),
                                "rulings": sorted(rulings),
                                "ruling_hashes": ruling_hashes}), 0)
        return ManifestImport(manifest_id, repo, ref, sha, len(digests),
                              len(rulings), digests, tuple(sorted(rulings)),
                              pusher is not None, True)

    def manifest_scopes(self, conn, manifest_id=None):
        """{scope id: canonical sha256} for the pin, read from its import event."""
        if manifest_id is None:
            # the pin is the first import (AUT-2 R21), never the newest
            row = conn.execute("SELECT id FROM g0_manifest ORDER BY rowid "
                               "LIMIT 1").fetchone()
        else:
            row = conn.execute("SELECT id FROM g0_manifest WHERE id=?",
                               (manifest_id,)).fetchone()
        if row is None:
            return {}
        event = conn.execute(
            "SELECT payload FROM events WHERE entity_type='manifest' AND "
            "entity_id=? AND kind='import' ORDER BY seq DESC LIMIT 1",
            (row[0],)).fetchone()
        if event is None:
            return {}
        payload = json.loads(event[0] or "{}")
        return dict(payload.get("scopes") or {})

    def manifest_files(self, conn, manifest_id=None):
        """{scope id: its path} for the pin, from its import event.

        M-4: the manifest names each scope's own `file`, and that path is what
        the gate reads at the base; the twelve standard paths are only what an
        import from before the paths were stored falls back to.
        """
        if manifest_id is None:
            row = conn.execute("SELECT id FROM g0_manifest ORDER BY rowid "
                               "LIMIT 1").fetchone()
        else:
            row = conn.execute("SELECT id FROM g0_manifest WHERE id=?",
                               (manifest_id,)).fetchone()
        if row is None:
            return {}
        event = conn.execute(
            "SELECT payload FROM events WHERE entity_type='manifest' AND "
            "entity_id=? AND kind='import' ORDER BY seq DESC LIMIT 1",
            (row[0],)).fetchone()
        if event is None:
            return {}
        payload = json.loads(event[0] or "{}")
        return dict(payload.get("files") or {})

    def manifest_rulings(self, conn, manifest_id=None):
        """{ruling id: canonical text hash} for the pin, from its import event."""
        if manifest_id is None:
            row = conn.execute("SELECT id FROM g0_manifest ORDER BY rowid "
                               "LIMIT 1").fetchone()
        else:
            row = conn.execute("SELECT id FROM g0_manifest WHERE id=?",
                               (manifest_id,)).fetchone()
        if row is None:
            return {}
        event = conn.execute(
            "SELECT payload FROM events WHERE entity_type='manifest' AND "
            "entity_id=? AND kind='import' ORDER BY seq DESC LIMIT 1",
            (row[0],)).fetchone()
        if event is None:
            return {}
        payload = json.loads(event[0] or "{}")
        return dict(payload.get("ruling_hashes") or {})

    # -- the A/B verdict and the waiver record (AB-1) ----------------------
    def record_ab_run(self, conn, run_id, arm, tree_sha, manifest_hash,
                      sprint=None, attempt_no=1, status="queued", at=""):
        at = _clock(at)
        _check_text("record_ab_run", "run", run_id, required=True)
        _check_text("record_ab_run", "tree", tree_sha, required=True)
        _check_text("record_ab_run", "manifest", manifest_hash, required=True)
        if arm not in schema.ARMS:
            _refuse("record_ab_run", ifc.ILLEGAL_TRANSITION,
                    f"{arm!r} is not an arm")
        if status not in schema.AB_RUN_STATUSES:
            _refuse("record_ab_run", ifc.ILLEGAL_TRANSITION,
                    f"{status!r} is not a run status")
        with _Unit(conn):
            conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, started_at, status) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, arm, sprint, attempt_no, tree_sha, manifest_hash, at,
                 status))
            return self.append(conn, ifc.Event(
                event_id=self._event_id("ab_run", run_id, "create", 1),
                kind="ab", entity_type="ab_run", entity_id=run_id, at=at,
                evidence_hash=manifest_hash,
                payload={"arm": arm, "tree_sha": tree_sha,
                         "status": status}), 0)

    def advance_ab_run(self, conn, run_id, status, expected_revision, at=""):
        at = _clock(at)
        _check_int("advance_ab_run", "expected_revision", expected_revision)
        if status not in schema.AB_RUN_STATUSES:
            _refuse("advance_ab_run", ifc.ILLEGAL_TRANSITION,
                    f"{status!r} is not a run status")
        with _Unit(conn):
            row = self._row(conn, "ab_runs", "id", run_id)
            if row is None:
                _refuse("advance_ab_run", ifc.ARGUMENT_MISSING,
                        f"no A/B run {run_id!r}")
            if status not in AB_RUN_TRANSITIONS.get(row["status"], ()) \
                    and status != row["status"]:
                _refuse("advance_ab_run", ifc.ILLEGAL_TRANSITION,
                        f"an A/B run goes {row['status']} -> "
                        f"{AB_RUN_TRANSITIONS.get(row['status'], ())}, not "
                        f"{status!r}")
            current = self.current_revision(conn, "ab_run", run_id)
            if expected_revision != current:
                _refuse("advance_ab_run", ifc.STALE_REVISION,
                        f"expected {expected_revision}, current {current}")
            conn.execute("UPDATE ab_runs SET status=?, ended_at=? WHERE id=?",
                         (status,
                          at if status in ("complete", "failed", "aborted")
                          else None, run_id))
            # `ab_runs` is a status list with no transition table in the schema,
            # so the step is in the payload and the table is checked above.
            return self.append(conn, ifc.Event(
                event_id=self._event_id("ab_run", run_id, status,
                                        current + 1),
                kind="ab", entity_type="ab_run", entity_id=run_id, at=at,
                payload={"tree_sha": row["tree_sha"], "from": row["status"],
                         "to": status}), current)

    def record_verdict(self, conn, verdict_id, sprint, a_run, a_tree_sha, verdict,
                       compared_paths, b_run=None, b_tree_sha=None,
                       a_repeat_run=None, planted_checked=0, noise_floor=None,
                       declared_changes=None, attempt_no=1, items=(),
                       waivers=(), at=""):
        """One recorded verdict, with its per-path items, inside one unit.

        The four collections are turned into lists **once**, at the top: a
        generator would otherwise be consumed by the first reader and lost while
        the call reported success (round 5). Everything that decides is then one
        table, `_verdict_table`, whose rows are AB-1's (plan line 183) and are
        written out in `docs/steps/S2-P02.md`.
        """
        at = _clock(at)
        paths = _as_list("record_verdict", "compared_paths", compared_paths)
        items = _as_list("record_verdict", "items", items)
        waivers = _as_list("record_verdict", "waivers", waivers)
        declared = _as_list("record_verdict", "declared_changes",
                            declared_changes)
        items = [list(entry) if isinstance(entry, (list, tuple)) else entry
                 for entry in items]
        waivers = [list(entry) if isinstance(entry, (list, tuple)) else entry
                   for entry in waivers]
        _check_text("record_verdict", "verdict id", verdict_id, required=True)
        _check_text("record_verdict", "sprint", sprint, required=True)
        _check_text("record_verdict", "a_run", a_run, required=True)
        _check_text("record_verdict", "a_tree", a_tree_sha, required=True)
        if verdict not in schema.VERDICTS:
            _refuse("record_verdict", ifc.ILLEGAL_TRANSITION,
                    f"{verdict!r} is not a verdict; known: "
                    f"{list(schema.VERDICTS)}")
        if not paths:
            _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                    "compared_paths is a list of paths")
        for path in paths:
            _check_text("record_verdict", "a compared path", path,
                        required=True)
        for path in declared:
            _check_text("record_verdict", "a declared change", path,
                        required=True)
        with _Unit(conn):
            a_row = self._row(conn, "ab_runs", "id", a_run)
            if a_row is None:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        f"no A/B run {a_run!r}")
            b_row = self._row(conn, "ab_runs", "id", b_run) \
                if b_run is not None else None
            if b_run is not None and b_row is None:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        f"no A/B run {b_run!r}")
            if verdict in ("PASS", "FAIL", "NO OUTPUT CHANGE"):
                for run, arm in ((a_row, "A"), (b_row, "B")):
                    if run is None:
                        _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                                f"a {verdict} needs both arms")
                    if run["status"] != "complete":
                        _refuse("record_verdict", ifc.STALE_REVISION,
                                f"the {arm} run is {run['status']!r}, not "
                                f"complete; a {verdict} needs a finished run")
                if a_row["manifest_hash"] != b_row["manifest_hash"]:
                    _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                            "the two arms ran different manifests, so they are "
                            "not comparable")
                if verdict in ("PASS", "NO OUTPUT CHANGE"):
                    self._check_repeat(conn, a_row, a_run, a_repeat_run, verdict)
            if verdict in ("PASS", "NO OUTPUT CHANGE"):
                flip = conn.execute(
                    "SELECT 1 FROM ab_verdicts WHERE verdict='FAIL' AND "
                    "a_tree_sha=? AND b_tree_sha=?",
                    (a_tree_sha, b_tree_sha)).fetchone()
                if flip is not None:
                    _refuse("record_verdict", ifc.STALE_REVISION,
                            "the same two trees already recorded a FAIL; a "
                            f"same-tree flip is not a {verdict} (CTL-5)")
            self._verdict_table(verdict, paths, items, waivers, declared)
            conn.execute(
                "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
                "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
                "noise_floor, compared_paths, declared_changes, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (verdict_id, sprint, a_run, a_repeat_run, b_run, a_tree_sha,
                 b_tree_sha, attempt_no, verdict, planted_checked, noise_floor,
                 json.dumps(paths, separators=(",", ":")),
                 json.dumps(declared, separators=(",", ":"))
                 if declared else None, at))
            made = self.append(conn, ifc.Event(
                event_id=self._event_id("ab_verdict", verdict_id, "create", 1),
                kind="ab", entity_type="ab_verdict", entity_id=verdict_id,
                at=at, evidence_hash=a_tree_sha,
                payload={"sprint": sprint, "verdict": verdict, "a_run": a_run,
                         "b_run": b_run, "paths": paths,
                         "declared_changes": declared,
                         "a_repeat_run": a_repeat_run}), 0)
            for number, entry in enumerate(items, 1):
                item_id, path, result = entry
                self._record_item(conn, item_id or "I-%s-%d" % (verdict_id,
                                                                number),
                                  verdict_id, path, result, None, at=at)
            for number, entry in enumerate(waivers, 1):
                item, source, text = entry
                self._record_waiver(conn, "W-%s-%d" % (verdict_id, number),
                                    verdict_id, item, source, text, at=at)
            return made

    def _check_repeat(self, conn, a_row, a_run, a_repeat_run, verdict):
        """AB-1: both verdicts need a finished repeat A of this very run."""
        if a_repeat_run is None:
            _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                    f"a {verdict} needs the repeated A that measured its noise "
                    f"floor")
        if a_repeat_run == a_run:
            _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                    "the repeated A is A itself, so it measures nothing")
        repeat = self._row(conn, "ab_runs", "id", a_repeat_run)
        if repeat is None or repeat["arm"] != "A":
            _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                    f"{a_repeat_run!r} is not an A run")
        if repeat["manifest_hash"] != a_row["manifest_hash"]:
            _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                    "the repeated A does not share A's manifest, so the noise "
                    "floor is not this run's")
        if repeat["tree_sha"] != a_row["tree_sha"]:
            _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                    "the repeated A ran on another tree, so it is not this "
                    "run's noise floor")
        if repeat["status"] != "complete":
            _refuse("record_verdict", ifc.STALE_REVISION,
                    f"the repeated A is {repeat['status']!r}, not complete; a "
                    f"{verdict} needs the noise floor it measured")

    @staticmethod
    def _verdict_table(verdict, paths, items, waivers, declared):
        """AB-1's table, one place, no special cases (plan line 183).

        | item result        | PASS                                   | NO OUTPUT CHANGE |
        |--------------------|----------------------------------------|------------------|
        | `same`             | yes, unless declared (a declared change | yes              |
        |                    | must be present: refused)               |                  |
        | `changed`, `added` | only if declared for this item, or      | refused          |
        |                    | waived for it                           |                  |
        | `missing`,         | only if waived for exactly this item    | only if waived   |
        | `not_measured`     |                                         |                  |

        Common rows: every compared path has exactly one item, every item names
        a compared path and there is at least one; a declared change names a
        path with an item; a NO OUTPUT CHANGE declares nothing; a waiver names an
        item of this verdict that is not `same`, carries a source and a text, and
        is one per item.
        """
        full = verdict in ("PASS", "NO OUTPUT CHANGE")
        by_path = {}
        for entry in items:
            if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        "an item is (id, path, result)")
            _item_id, path, result = entry
            _check_text("record_verdict", "an item's path", path,
                        required=True)
            if path not in paths:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        f"item path {path!r} is not a compared path")
            if path in by_path:
                _refuse("record_verdict", ifc.DUPLICATE_EVENT,
                        f"two items for {path!r}; a compared path has exactly "
                        f"one")
            if result not in schema.AB_ITEM_RESULTS:
                _refuse("record_verdict", ifc.ILLEGAL_TRANSITION,
                        f"{result!r} is not an item result")
            by_path[path] = result
        if full:
            if not items:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        f"a {verdict} carries at least one item")
            missing = [path for path in paths if path not in by_path]
            if missing:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        f"no item for {missing}; every compared path has one")
            for path in declared:
                if path not in paths:
                    _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                            f"declared change {path!r} is not a compared path")
                if path not in by_path:
                    _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                            f"declared change {path!r} has no item")
        covered = {}
        for entry in waivers:
            if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        "a waiver is (item, owner source, text)")
            item, source, text = entry
            _check_text("record_verdict", "a waiver's item", item,
                        required=True)
            _check_text("record_verdict", "a waiver's owner source", source)
            _check_text("record_verdict", "a waiver's text", text)
            if not isinstance(source, str) or not source.strip():
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        "a waiver carries the owner's source id")
            if not isinstance(text, str) or not text.strip():
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        "a waiver carries its text")
            if item not in by_path:
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        f"waiver item {item!r} is not an item of this verdict")
            if by_path[item] == "same":
                _refuse("record_verdict", ifc.ARGUMENT_MISSING,
                        f"item {item!r} did not change; there is nothing to "
                        f"waive")
            if item in covered:
                _refuse("record_verdict", ifc.DUPLICATE_EVENT,
                        f"two waivers for {item!r}; a waiver covers one item")
            covered[item] = True
        if verdict == "NO OUTPUT CHANGE" and declared:
            _refuse("record_verdict", ifc.STALE_REVISION,
                    "a NO OUTPUT CHANGE declares no change")
        if verdict not in ("PASS", "NO OUTPUT CHANGE"):
            # FAIL, NOT_MEASURED and INCOMPLETE are stored with any item
            # results, a not_measured or missing one included and without a
            # waiver: only the two verdicts above judge a result row
            return
        for path, result in by_path.items():
            if result == "same":
                if verdict == "PASS" and path in declared:
                    _refuse("record_verdict", ifc.STALE_REVISION,
                            f"{path!r} is declared changed and is the same: the "
                            f"declared change is not present")
                continue
            if result in ("changed", "added"):
                if verdict == "NO OUTPUT CHANGE":
                    _refuse("record_verdict", ifc.STALE_REVISION,
                            f"{path!r} is {result}, so this is not a NO OUTPUT "
                            f"CHANGE")
                if verdict == "PASS" and path not in declared \
                        and path not in covered:
                    _refuse("record_verdict", ifc.STALE_REVISION,
                            f"{path!r} changed without being declared; a PASS "
                            f"names every change (AB-1)")
                continue
            if path not in covered:
                _refuse("record_verdict", ifc.STALE_REVISION,
                        f"{path!r} is {result}; a {verdict} needs the owner's "
                        f"waiver for exactly that item (AB-1)")

    def record_ab_item(self, conn, item_id, verdict_id, path, result,
                       detail=None, at=None):
        """One item of a verdict that is still being collected."""
        at = _clock(at)
        with _Unit(conn):
            row = self._row(conn, "ab_verdicts", "id", verdict_id)
            if row is None:
                _refuse("record_ab_item", ifc.ARGUMENT_MISSING,
                        f"no verdict {verdict_id!r}")
            if row["verdict"] in FINAL_VERDICTS:
                _refuse("record_ab_item", ifc.STALE_REVISION,
                        f"verdict {verdict_id!r} is final ({row['verdict']}); "
                        f"an item is recorded with it, not after it")
            return self._record_item(conn, item_id, verdict_id, path, result,
                                     detail, at=at)

    def _record_item(self, conn, item_id, verdict_id, path, result, detail,
                     at=""):
        at = _clock(at)
        _check_text("record_ab_item", "item", item_id, required=True)
        _check_text("record_ab_item", "path", path, required=True)
        if result not in schema.AB_ITEM_RESULTS:
            _refuse("record_ab_item", ifc.ILLEGAL_TRANSITION,
                    f"{result!r} is not an item result")
        conn.execute("INSERT INTO ab_items(id, verdict_id, path, result, detail) "
                     "VALUES(?, ?, ?, ?, ?)",
                     (item_id, verdict_id, path, result, detail))
        return self.append(conn, ifc.Event(
            event_id=self._event_id("ab_item", item_id, "create", 1),
            kind="ab", entity_type="ab_item", entity_id=item_id, at=at,
            payload={"verdict_id": verdict_id, "path": path,
                     "result": result}), 0)

    def waiver(self, conn, waiver_id, verdict_id, item, owner_source_id, text,
               at=""):
        at = _clock(at)
        """One owner waiver of one item of one verdict (AB-1); never transferable."""
        _check_text("waiver", "waiver", waiver_id, required=True)
        _check_text("waiver", "verdict", verdict_id, required=True)
        _check_text("waiver", "item", item, required=True)
        _check_text("waiver", "owner source", owner_source_id)
        _check_text("waiver", "text", text)
        if not owner_source_id or not owner_source_id.strip():
            _refuse("waiver", ifc.ARGUMENT_MISSING,
                    "a waiver carries the owner's source id")
        if not text or not text.strip():
            _refuse("waiver", ifc.ARGUMENT_MISSING, "a waiver carries its text")
        with _Unit(conn):
            row = conn.execute(
                "SELECT result FROM ab_items WHERE verdict_id=? AND path=?",
                (verdict_id, item)).fetchone()
            if row is None:
                _refuse("waiver", ifc.ARGUMENT_MISSING,
                        f"verdict {verdict_id!r} has no item {item!r}; a "
                        "waiver covers an item of a verdict, never another "
                        "verdict's")
            if row[0] == "same":
                _refuse("waiver", ifc.ARGUMENT_MISSING,
                        f"item {item!r} did not change; there is nothing to "
                        "waive")
            return self._record_waiver(conn, waiver_id, verdict_id, item,
                                       owner_source_id, text, at=at)

    def _record_waiver(self, conn, waiver_id, verdict_id, item, owner_source_id,
                       text, at=""):
        conn.execute("INSERT INTO waivers(id, verdict_id, item, "
                     "owner_source_id, text, created_at, transferable) "
                     "VALUES(?, ?, ?, ?, ?, ?, 0)",
                     (waiver_id, verdict_id, item, owner_source_id, text, at))
        self.append(conn, ifc.Event(
            event_id=self._event_id("waiver", waiver_id, "create", 1),
            kind="ab", entity_type="waiver", entity_id=waiver_id, at=at,
            payload={"verdict_id": verdict_id, "item": item,
                     "owner_source_id": owner_source_id,
                     "text": text}), 0)
        return Waiver(waiver_id, verdict_id, item, owner_source_id, text, 0)

    def waiver_for(self, conn, verdict_id, item):
        row = conn.execute(
            "SELECT id, verdict_id, item, owner_source_id, text, transferable "
            "FROM waivers WHERE verdict_id=? AND item=? ORDER BY rowid DESC "
            "LIMIT 1", (verdict_id, item)).fetchone()
        return Waiver(*row) if row is not None else None


def _event(row):
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        payload = {}
    return ifc.Event(
        event_id=row["id"], kind=row["kind"], entity_type=row["entity_type"],
        entity_id=row["entity_id"], at=row["at"], actor=row["actor"],
        actor_role=row["actor_role"], ticket_key=row["ticket_key"],
        run_id=row["run_id"], state_from=row["state_from"],
        state_to=row["state_to"], revision_before=row["revision_before"],
        revision_after=row["revision_after"],
        evidence_hash=row["evidence_hash"], sha256=row["sha256"],
        register_revision=row["register_revision"], payload=payload)
