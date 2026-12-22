#!/usr/bin/env python3
"""grant_register — P07: the authority register on control.db (AUT-1, AUT-2).

The register is where authority lives: the owner's rulings, the grants a step
activates, the relays that pass the owner's words on, the owner's holds with
their release predicates, and the directives that reach a ticket. It implements
the frozen `AuthorityRegister` interface (`core/interfaces.py`) on the connection
`Ledger.connection()` hands out, so one store has one open path and the guards
`state_schema` configured (on the shipped connection) are the ones in force.

Three rules shape every call.

*One approval, one act.* A grant is created `pending` and becomes `active` by a
step (`activate_grant`); `consume_grant` spends it for exactly one named action,
and after that neither the grant nor its source can approve again — a second
grant of the same scope and source is refused, whatever the consumed row's later
state is (a revocation included). A revoked grant has no route back to `pending`
or `active`, not through this module and not through the store (the schema's
state table enforces it). The expiry sweep filters `consumed_at IS NULL`: a
consumed grant is final, and an unfiltered `UPDATE` aborts on it and leaves every
other grant alive.

*The owner channel, and nothing else.* A grant is authority only when its source
is the owner's: a transcript (`source_kind='user_message'`), a governor prompt, a
ticket body and a relayed ruling all approve nothing. What this module cannot do
under one login (plan 3.1) is prove that a comment the store was *told* is the
owner's was typed by the owner: an `owner_comment` grant is accepted as the owner
channel, and it is refused when the store records another author for that same
source id. That limit is stated, not closed. A ticket key is not a
comment id, so it cannot be a grant's source at all; a directive is created from
an owner-authored ruling whose text it carries verbatim, never from ticket text.
Two relays from sessions with one name stay apart because the key is the session
id and the sequence; relays that claim one ruling with different words open a
`relay_conflicts` row, which is what holds the work that depends on that ruling.

*Only the pinned blob approves a scope or a 7.1 ruling.* P02's `import_manifest`
pins the first `g0_manifest` row (repo, ref, commit SHA, pushing account) and
refuses every later blob that would replace a scope or an owner ruling. This
module is the reader that answers the approval question: `scope_approved` and
`import_rulings` take their hashes from **that** pin's import event, never from
another `g0_manifest` row and never from the file on disk. A later commit that
replaces a scope *and* its declared hash is not that blob and approves nothing.

The register revision (LED-2 R24) is the one a request must carry:
`revision(ticket)` = the highest revision the ledger recorded for that ticket
plus, for each standing-rule entity (`grant`, `hold`, `ruling`, `relay`,
`directive`, `manifest`), the highest revision it recorded for that entity type.
It is monotone in both arguments, so a change on another ticket does not move a
request for this one while a standing rule does.

Every write reads the facts it depends on again inside the same `BEGIN IMMEDIATE`
transaction as the write, appends the ledger event first and then moves the row,
and reports success only after COMMIT returned. Every raw `sqlite3` error becomes
a documented refusal; a busy store is `lock_held`.

Refusal codes used beyond a call's own documented list (each is in `CODES`; the
exact frozen-file wish is written in the step report): `GRANT_CONSUMED` for
`record_grant` and `consume_grant` on a spent approval, `DUPLICATE_EVENT` for an
id already used with other content, `ILLEGAL_TRANSITION` for a grant state with
no route, `LOCK_HELD` and `SCHEMA_REFUSED` for the store itself, and
`MEASUREMENT_UNREGISTERED` for a measurement on a script the ruling did not
register.

Stdlib only, Python 3.10.
"""
import json
import re
import sqlite3
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

import incidents
import interfaces as ifc
import ledger
import state_schema as schema

INTERFACE = "AuthorityRegister"

#: One UTC spelling (4.3a item 6): `YYYY-MM-DDTHH:MM:SS`, no offset, no `Z`.
UTC_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$",
                         re.ASCII)
UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"

#: The entity types whose events are the standing rules a request's revision
#: covers (the register's own rows; the ticket's revision comes on top).
STANDING_ENTITIES = ("grant", "hold", "ruling", "relay", "directive", "manifest")

#: The one grant state a caller may ask for at creation: `pending`. `active` is
#: reached by `activate_grant`, a step of its own (one approval, one act).
CREATED_STATES = ("pending", "active")

COMMENT_KINDS = ("owner_comment", "pr_comment")

#: The register's record of the incident close channel (CARRY, S1b): the role a
#: close takes is a string the caller supplies, so under one login the channel is
#: `possible` and never `refused`. The word itself is read from `core/incidents.py`
#: at call time — this module does not keep a second copy of it.
INCIDENT_CLOSE_CHANNEL = "incident_close"

_UNIT_COUNTER = [0]


# ---------------------------------------------------------------------------
# Refusals.
# ---------------------------------------------------------------------------

def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _store_refusal(call, error):
    """A raw store error, said in words a caller can act on."""
    if isinstance(error, sqlite3.ProgrammingError):
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.ARGUMENT_MISSING,
            "the connection is closed or cannot be used: nothing was written")
    if isinstance(error, sqlite3.IntegrityError):
        broken = str(error)
        lowered = broken.lower()
        for marker, code, why in (
                ("grant_already_consumed", ifc.GRANT_CONSUMED,
                 "the approval is spent; one approval is one act"),
                ("grant_source_consumed", ifc.GRANT_CONSUMED,
                 "a grant from this scope and source was already consumed; "
                 "one approval is one act"),
                ("grant_transition", ifc.ILLEGAL_TRANSITION,
                 "the grant's state table has no pair for that move"),
                ("grant_not_active", ifc.GRANT_MISSING,
                 "only an active grant is consumed"),
                ("grant_expired", ifc.GRANT_EXPIRED,
                 "the grant is past its expiry"),
                ("grant_inserted_consumed", ifc.ARGUMENT_MISSING,
                 "a grant is never inserted already consumed"),
                ("definitional_closed", ifc.ADJUDICATION_OPEN,
                 "the ruling is closed and final"),
                ("ruling_candidates_closed", ifc.ADJUDICATION_OPEN,
                 "a closed ruling's candidates are final"),
                ("measurement_final", ifc.ADJUDICATION_OPEN,
                 "a closed ruling's measurement is final"),
                ("chosen_candidate_missing", ifc.ARGUMENT_MISSING,
                 "the candidate is not one of the ruling's"),
                ("measurement_not_discriminating", ifc.MEASUREMENT_NOT_DISCRIMINATING,
                 "the measurement does not discriminate")):
            if marker in lowered:
                return ifc.InterfaceRefused(INTERFACE, call, code,
                                            f"{why}: {broken}")
        if "unique" in lowered:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.DUPLICATE_EVENT,
                f"that row already exists: {broken}")
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.ARGUMENT_MISSING,
            f"a constraint the arguments break: {broken}")
    message = str(error)
    lowered = message.lower()
    if "readonly" in lowered or "read-only" in lowered:
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.SCHEMA_REFUSED,
            "the store is not writable (a read-only handle or volume); "
            "retrying does not help")
    if "locked" in lowered or "busy" in lowered:
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.LOCK_HELD,
            "another writer holds the store, or this transaction's snapshot is "
            "stale: end the transaction and begin it again")
    if "disk i/o" in lowered or "disk full" in lowered:
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.SCHEMA_REFUSED,
            "the store's write failed on disk; the transaction was rolled back")
    return ifc.InterfaceRefused(INTERFACE, call, ifc.SCHEMA_REFUSED,
                                f"the store refused the write: {message}")


class _Unit:
    """One unit of work on the ledger's connection.

    The ledger's own unit is not reused because it maps every store error to a
    `Ledger` refusal; this one names the register and its own codes. The
    semantics are the ledger's: the caller's transaction when there is one (a
    savepoint), `BEGIN IMMEDIATE` when there is not, success reported only after
    COMMIT returned, and a refusal rolls the unit back.
    """

    def __init__(self, conn, call):
        self.conn = conn
        self.call = call
        self.name = None
        try:
            self.own = not conn.in_transaction
        except sqlite3.Error as exc:
            raise _store_refusal(call, exc) from None

    def __enter__(self):
        try:
            if self.own:
                self.conn.execute("BEGIN IMMEDIATE")
            else:
                _UNIT_COUNTER[0] += 1
                self.name = "bvh_register_%d" % _UNIT_COUNTER[0]
                self.conn.execute("SAVEPOINT %s" % self.name)
        except sqlite3.Error as exc:
            raise _store_refusal(self.call, exc) from None
        return self

    def __exit__(self, kind, exc, trace):
        if self.own:
            if exc is None:
                try:
                    self.conn.execute("COMMIT")
                except sqlite3.Error as error:
                    self._rollback()
                    raise _store_refusal(self.call, error) from None
            else:
                self._rollback()
        elif self.name is not None:
            if exc is None:
                try:
                    self.conn.execute("RELEASE %s" % self.name)
                except sqlite3.Error as error:
                    self._rollback_nested()
                    raise _store_refusal(self.call, error) from None
            else:
                self._rollback_nested()
        if isinstance(exc, sqlite3.Error):
            raise _store_refusal(self.call, exc) from None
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


# ---------------------------------------------------------------------------
# Types the store must hold exactly as given.
# ---------------------------------------------------------------------------

def _text(call, name, value, required=False):
    if value is None:
        if required:
            _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is required")
        return None
    if type(value) is not str:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} must be a string, not {type(value).__name__}")
    if required and not value.strip():
        _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is required")
    return value


def _utc(call, name, value):
    """One UTC spelling only; a text that is not that shape is refused here.

    `None` and the empty string both mean "not given" — a caller's `at=""` is the
    store's clock, not an argument.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    _text(call, name, value, required=True)
    if UTC_PATTERN.match(value) is None:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} is {value!r}; one spelling only "
                f"(YYYY-MM-DDTHH:MM:SS, UTC, no offset)")
    try:
        datetime.strptime(value, UTC_FORMAT)
    except ValueError:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} is {value!r}, which is not a real day and time")
    return value


def _integer(call, name, value, minimum=0):
    if value is None:
        return None
    if type(value) is not int or isinstance(value, bool):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} must be an integer, not {type(value).__name__}")
    if value < minimum:
        _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is below {minimum}")
    return value


def _clock(at):
    if isinstance(at, str) and at.strip():
        return at
    return datetime.now().strftime(UTC_FORMAT)


def _new_id(prefix):
    return "%s-%s" % (prefix, uuid.uuid4().hex[:16])


# ---------------------------------------------------------------------------
# The register.
# ---------------------------------------------------------------------------

class AuthorityRegister:
    """`AuthorityRegister` on the real store (AUT-1, AUT-2, and AUT-7's storage).

    `authority` is the `Ledger` (or anything that hands out the migrated
    connection); `definitional` is an optional collaborator that implements the
    four definitional calls — `P08`'s `core/definitional.py` passes one there, so
    those rules live in one place and there is still one store.
    """

    service = INTERFACE

    def __init__(self, authority, definitional=None):
        if not hasattr(authority, "connection"):
            raise TypeError("the register needs a ledger to share its connection")
        self.ledger = authority
        self._definitional = definitional or _DefinitionalStore(self)

    # -- the store ---------------------------------------------------------
    def connection(self):
        return self.ledger.connection()

    def contract_seed(self):
        return {}

    def incident_close_channel(self) -> Dict[str, Any]:
        """CARRY (S1b): the incident close channel, as `possible` and never refused."""
        return {
            "channel": INCIDENT_CLOSE_CHANNEL,
            "assurance": incidents.OWNER_CHANNEL_ASSURANCE,
            "basis": ("the role a close takes is a string the caller supplies "
                      "(core/incidents.py); under one login nothing tells an "
                      "agent's close from the owner's"),
            "refusal": None,
        }

    # -- the revision a request carries (LED-2 R24) ------------------------
    def revision(self, ticket_key: Optional[str] = None) -> int:
        conn = self.connection()
        if ticket_key is not None:
            _text("revision", "ticket_key", ticket_key, required=True)
        total = 0
        if ticket_key is not None:
            total += _highest(conn, "ticket", ticket_key)
        for entity in STANDING_ENTITIES:
            total += _highest(conn, entity, None)
        return int(total)

    # -- the pin (AUT-2 R21) ----------------------------------------------
    def pin(self) -> Dict[str, Any]:
        """The G0 manifest blob that approves, or a refusal — never `{}`."""
        conn = self.connection()
        row = conn.execute("SELECT * FROM g0_manifest ORDER BY rowid LIMIT 1"
                           ).fetchone()
        if row is None:
            _refuse("pin", ifc.SCHEMA_REFUSED,
                    "no G0 manifest is recorded, so nothing is approved; a "
                    "store with no pin is not the same as 'nothing approved'")
        event = conn.execute(
            "SELECT payload FROM events WHERE entity_type='manifest' AND "
            "entity_id=? AND kind='import' ORDER BY seq LIMIT 1",
            (row["id"],)).fetchone()
        if event is None:
            _refuse("pin", ifc.SCHEMA_REFUSED,
                    f"the pinned row {row['id']!r} has no import event: the "
                    f"store is not the shape a pin makes")
        try:
            payload = json.loads(event[0] or "{}")
        except (TypeError, ValueError) as exc:
            _refuse("pin", ifc.SCHEMA_REFUSED,
                    f"the pin's import event is not readable: {exc}")
        if not isinstance(payload, dict):
            _refuse("pin", ifc.SCHEMA_REFUSED, "the pin's event is not an object")
        scopes = payload.get("scopes")
        rulings = payload.get("ruling_hashes")
        for name, found in (("scopes", scopes), ("rulings", rulings)):
            if not isinstance(found, dict) or not found:
                _refuse("pin", ifc.SCHEMA_REFUSED,
                        f"the pin holds no {name}; a pin without them approves "
                        f"nothing and this reader refuses rather than answering "
                        f"an empty answer")
        return {"id": row["id"], "repo": row["repo"], "ref": row["ref"],
                "sha": row["sha"], "pusher": row["pusher"],
                "scopes": dict(scopes), "ruling_hashes": dict(rulings)}

    def pinned_scopes(self) -> Dict[str, str]:
        return self.pin()["scopes"]

    def pinned_rulings(self) -> Dict[str, str]:
        return self.pin()["ruling_hashes"]

    def scope_approved(self, scope_id: str, text) -> bool:
        """True only when `text` is the bytes the pinned blob approved."""
        _text("scope_approved", "scope_id", scope_id, required=True)
        if not isinstance(text, (str, bytes, bytearray)):
            _refuse("scope_approved", ifc.ARGUMENT_MISSING,
                    "a scope's text is bytes or a string")
        pinned = self.pin()["scopes"].get(scope_id)
        if pinned is None:
            return False
        return ledger.text_hash(text) == pinned

    def import_rulings(self, manifest: Dict[str, Any], at: str = "",
                       manifest_id: Optional[str] = None) -> List[ifc.Ruling]:
        """Store the 7.1 rulings the pinned blob holds, verbatim.

        The blob is the caller's read of the pinned commit; every text must hash
        to what the pin recorded for that id, and the set of ids must be the
        pin's. A blob one byte away from the pin is refused, whatever its own
        hash says.
        """
        if not isinstance(manifest, dict):
            _refuse("import_rulings", ifc.SCHEMA_REFUSED,
                    "the manifest is not an object")
        at = _clock(at)
        conn = self.connection()
        with _Unit(conn, "import_rulings"):
            return self._import_rulings(conn, manifest, at, manifest_id)

    def _import_rulings(self, conn, manifest, at, manifest_id):
        pin = self.pin()
        if manifest_id is not None and manifest_id != pin["id"]:
            _refuse("import_rulings", ifc.SCHEMA_REFUSED,
                    f"{manifest_id!r} is not the pinned import {pin['id']!r}; "
                    f"only the pin approves")
        offered = {}
        for section in ("rulings", "defaults"):
            found = manifest.get(section) or {}
            if not isinstance(found, dict):
                _refuse("import_rulings", ifc.SCHEMA_REFUSED,
                        f"the manifest's {section} is not a mapping")
            offered.update(found)
        pinned = pin["ruling_hashes"]
        missing = sorted(set(pinned) - set(offered))
        extra = sorted(set(offered) - set(pinned))
        if missing or extra:
            _refuse("import_rulings", ifc.SCHEMA_REFUSED,
                    f"the blob is not the pin: it holds {len(offered)} of "
                    f"{len(pinned)}; missing {missing}, not in the pin {extra}")
        digests = {}
        for ruling_id, text in offered.items():
            if type(ruling_id) is not str or type(text) is not str:
                _refuse("import_rulings", ifc.SCHEMA_REFUSED,
                        f"a ruling is not an id and a text: {ruling_id!r}")
            digests[ruling_id] = ledger.text_hash(text)
            if digests[ruling_id] != pinned[ruling_id]:
                _refuse("import_rulings", ifc.SCHEMA_REFUSED,
                        f"ruling {ruling_id} is not the text the pin approved "
                        f"({digests[ruling_id][:12]} != {pinned[ruling_id][:12]})")
        stored = []
        for ruling_id in sorted(offered):
            row = conn.execute("SELECT * FROM rulings WHERE id=?",
                               (ruling_id,)).fetchone()
            if row is not None:
                if row["text_hash"] != digests[ruling_id]                         or row["manifest_id"] != pin["id"]:
                    _refuse("import_rulings", ifc.SCHEMA_REFUSED,
                            f"ruling {ruling_id} is already stored with other "
                            f"text or another source; a row is not re-written by "
                            f"an import")
                stored.append(_as_ruling(row))
                continue
            conn.execute(
                "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
                "author_kind, verbatim, manifest_id, created_at) "
                "VALUES(?, 'owner_rule', ?, ?, ?, 'owner', 1, ?, ?)",
                (ruling_id, offered[ruling_id], digests[ruling_id], pin["sha"],
                 pin["id"], at))
            self.ledger.append(conn, ifc.Event(
                event_id="ruling:%s:import:1" % ruling_id, kind="ruling",
                entity_type="ruling", entity_id=ruling_id, at=at,
                payload={"manifest_id": pin["id"], "sha": pin["sha"],
                         "text_hash": digests[ruling_id]}), 0)
            stored.append(_as_ruling(conn.execute(
                "SELECT * FROM rulings WHERE id=?", (ruling_id,)).fetchone()))
        return stored

    # -- rulings, relays and directives -----------------------------------
    def record_ruling(self, ruling: ifc.Ruling) -> ifc.Ruling:
        if not isinstance(ruling, ifc.Ruling):
            _refuse("record_ruling", ifc.ARGUMENT_MISSING, "a Ruling is required")
        _text("record_ruling", "ruling_id", ruling.ruling_id, required=True)
        _text("record_ruling", "text", ruling.text, required=True)
        _text("record_ruling", "source_id", ruling.source_id, required=True)
        if ruling.kind not in schema.RULING_KINDS:
            _refuse("record_ruling", ifc.ARGUMENT_MISSING,
                    f"{ruling.kind!r} is not a ruling kind "
                    f"{list(schema.RULING_KINDS)}")
        if ruling.author_kind not in schema.AUTHOR_KINDS:
            _refuse("record_ruling", ifc.ARGUMENT_MISSING,
                    f"{ruling.author_kind!r} is not an author kind "
                    f"{list(schema.AUTHOR_KINDS)}")
        created = _utc("record_ruling", "created_at", ruling.created_at) or _clock("")
        # the stored hash is always the text's own: a hash the caller supplies
        # is a cache, never authority (AUT-2: the object that counts is the text)
        digest = ledger.text_hash(ruling.text)
        conn = self.connection()
        with _Unit(conn, "record_ruling"):
            if ruling.manifest_id is not None:
                pin = self.pin()
                if ruling.manifest_id != pin["id"]:
                    _refuse("record_ruling", ifc.SCHEMA_REFUSED,
                            f"{ruling.manifest_id!r} is not the pinned import; "
                            f"only the pin approves a ruling")
                if pin["ruling_hashes"].get(ruling.ruling_id) != digest:
                    _refuse("record_ruling", ifc.SCHEMA_REFUSED,
                            f"ruling {ruling.ruling_id} is not the text the pin "
                            f"approved")
            row = conn.execute("SELECT * FROM rulings WHERE id=?",
                               (ruling.ruling_id,)).fetchone()
            if row is not None:
                if row["text_hash"] == digest and row["kind"] == ruling.kind \
                        and row["author_kind"] == ruling.author_kind:
                    return _as_ruling(row)
                _refuse("record_ruling", ifc.DUPLICATE_EVENT,
                        f"ruling {ruling.ruling_id} is already stored with "
                        f"other content")
            conn.execute(
                "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
                "author_kind, verbatim, manifest_id, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ruling.ruling_id, ruling.kind, ruling.text, digest,
                 ruling.source_id, ruling.author_kind, int(bool(ruling.verbatim)),
                 ruling.manifest_id, created))
            self.ledger.append(conn, ifc.Event(
                event_id="ruling:%s:create:1" % ruling.ruling_id, kind="ruling",
                entity_type="ruling", entity_id=ruling.ruling_id, at=created,
                payload={"kind": ruling.kind, "author_kind": ruling.author_kind,
                         "text_hash": digest,
                         "manifest_id": ruling.manifest_id}), 0)
        return ifc.Ruling(ruling.ruling_id, ruling.kind, ruling.text, digest,
                          ruling.source_id, ruling.author_kind,
                          ruling.verbatim, ruling.manifest_id, created)

    def record_relay(self, relay: ifc.Relay) -> ifc.Relay:
        if not isinstance(relay, ifc.Relay):
            _refuse("record_relay", ifc.ARGUMENT_MISSING, "a Relay is required")
        _text("record_relay", "relay_id", relay.relay_id, required=True)
        _text("record_relay", "session_id", relay.session_id, required=True)
        _text("record_relay", "ruling_claimed", relay.ruling_claimed,
              required=True)
        _text("record_relay", "text", relay.text, required=True)
        _integer("record_relay", "seq", relay.seq)
        created = _utc("record_relay", "created_at", relay.created_at) or _clock("")
        digest = ledger.text_hash(relay.text)
        conn = self.connection()
        with _Unit(conn, "record_relay"):
            if conn.execute("SELECT 1 FROM relays WHERE session_id=? AND seq=?",
                            (relay.session_id, relay.seq)).fetchone():
                _refuse("record_relay", ifc.DUPLICATE_EVENT,
                        f"session {relay.session_id!r} already relayed sequence "
                        f"{relay.seq}; a name is not an identity")
            conn.execute(
                "INSERT INTO relays(id, session_id, session_name, seq, "
                "ruling_claimed, text, text_hash, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (relay.relay_id, relay.session_id, relay.session_name,
                 relay.seq, relay.ruling_claimed, relay.text, digest, created))
            self.ledger.append(conn, ifc.Event(
                event_id="relay:%s:create:1" % relay.relay_id, kind="session",
                entity_type="relay", entity_id=relay.relay_id, at=created,
                payload={"session_id": relay.session_id,
                         "session_name": relay.session_name, "seq": relay.seq,
                         "ruling_claimed": relay.ruling_claimed,
                         "text_hash": digest}), 0)
            # one ruling, two words: the work that depends on it is held
            other = conn.execute(
                "SELECT * FROM relays WHERE ruling_claimed=? AND text_hash<>? "
                "ORDER BY created_at, id LIMIT 1",
                (relay.ruling_claimed, digest)).fetchone()
            if other is not None:
                conflict_id = _new_id("RC")
                conn.execute(
                    "INSERT INTO relay_conflicts(id, ruling_claimed, relay_a, "
                    "relay_b, state, created_at) VALUES(?, ?, ?, ?, 'open', ?)",
                    (conflict_id, relay.ruling_claimed, other["id"],
                     relay.relay_id, created))
                self.ledger.append(conn, ifc.Event(
                    event_id="relay-conflict:%s:open:1" % conflict_id,
                    kind="hold", entity_type="relay_conflict",
                    entity_id=conflict_id, at=created,
                    payload={"ruling_claimed": relay.ruling_claimed,
                             "relay_a": other["id"],
                             "relay_b": relay.relay_id}), 0)
        return ifc.Relay(relay.relay_id, relay.session_id, relay.session_name,
                         relay.seq, relay.ruling_claimed, relay.text, digest,
                         created)

    def relays(self, ruling_claimed: Optional[str] = None) -> List[ifc.Relay]:
        conn = self.connection()
        if ruling_claimed is None:
            rows = conn.execute("SELECT * FROM relays ORDER BY created_at, id"
                                ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM relays WHERE ruling_claimed=? "
                                "ORDER BY created_at, id",
                                (ruling_claimed,)).fetchall()
        return [_as_relay(row) for row in rows]

    def conflicts(self, open_only: bool = True) -> List[Dict[str, Any]]:
        conn = self.connection()
        sql = ("SELECT * FROM relay_conflicts%s ORDER BY created_at, id"
               % (" WHERE state='open'" if open_only else ""))
        return [dict(row) for row in conn.execute(sql).fetchall()]

    def relay_conflict_for(self, ruling_claimed: str) -> bool:
        _text("relay_conflict_for", "ruling_claimed", ruling_claimed,
              required=True)
        return self.connection().execute(
            "SELECT 1 FROM relay_conflicts WHERE ruling_claimed=? AND "
            "state='open'", (ruling_claimed,)).fetchone() is not None

    def record_directive(self, ruling_id: str, text: str,
                         ticket_key: Optional[str] = None,
                         at: str = "") -> Dict[str, Any]:
        """A directive is an owner ruling carried verbatim, never ticket text."""
        _text("record_directive", "ruling_id", ruling_id, required=True)
        _text("record_directive", "text", text, required=True)
        created = _utc("record_directive", "at", at) or _clock("")
        conn = self.connection()
        with _Unit(conn, "record_directive"):
            ruling = conn.execute("SELECT * FROM rulings WHERE id=?",
                                  (ruling_id,)).fetchone()
            if ruling is None:
                _refuse("record_directive", ifc.ARGUMENT_MISSING,
                        f"no owner ruling {ruling_id!r}: ticket text is data "
                        f"and creates no directive")
            if ruling["author_kind"] != "owner":
                _refuse("record_directive", ifc.ARGUMENT_MISSING,
                        f"ruling {ruling_id} is {ruling['author_kind']}-authored; "
                        f"only the owner's ruling becomes a directive")
            if ledger.text_hash(text) != ruling["text_hash"]:
                _refuse("record_directive", ifc.ARGUMENT_MISSING,
                        "a directive carries its ruling's text, not other words")
            directive_id = _new_id("DIR")
            conn.execute(
                "INSERT INTO directives(id, ruling_id, ticket_key, text, "
                "created_at) VALUES(?, ?, ?, ?, ?)",
                (directive_id, ruling_id, ticket_key, text, created))
            self.ledger.append(conn, ifc.Event(
                event_id="directive:%s:create:1" % directive_id, kind="ruling",
                entity_type="directive", entity_id=directive_id, at=created,
                ticket_key=ticket_key,
                payload={"ruling_id": ruling_id}), 0)
            return _as_directive(conn.execute(
                "SELECT * FROM directives WHERE id=?",
                (directive_id,)).fetchone())

    def directives(self, ticket_key: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self.connection()
        if ticket_key is None:
            rows = conn.execute("SELECT * FROM directives ORDER BY created_at, id"
                                ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM directives WHERE ticket_key=? "
                                "ORDER BY created_at, id",
                                (ticket_key,)).fetchall()
        return [_as_directive(row) for row in rows]

    def unwritten_directives(self,
                             ticket_key: Optional[str] = None) -> List[Dict[str, Any]]:
        """The directives a dispatch must write back to their ticket first."""
        return [row for row in self.directives(ticket_key)
                if row["written_back_at"] is None]

    def mark_directive_written_back(self, directive_id: str, comment_id: str,
                                   at: str = "") -> Dict[str, Any]:
        _text("mark_directive_written_back", "directive_id", directive_id,
              required=True)
        _text("mark_directive_written_back", "comment_id", comment_id,
              required=True)
        when = _utc("mark_directive_written_back", "at", at) or _clock("")
        conn = self.connection()
        with _Unit(conn, "mark_directive_written_back"):
            row = conn.execute("SELECT * FROM directives WHERE id=?",
                               (directive_id,)).fetchone()
            if row is None:
                _refuse("mark_directive_written_back", ifc.ARGUMENT_MISSING,
                        f"no directive {directive_id!r}")
            if row["written_back_at"] is not None:
                _refuse("mark_directive_written_back", ifc.ILLEGAL_TRANSITION,
                        f"directive {directive_id} was written back on "
                        f"{row['written_back_at']}")
            conn.execute("UPDATE directives SET written_back_at=?, "
                         "written_back_comment_id=? WHERE id=? AND "
                         "written_back_at IS NULL", (when, comment_id,
                                                     directive_id))
            self.ledger.append(conn, ifc.Event(
                event_id="directive:%s:written-back:1" % directive_id,
                kind="ruling", entity_type="directive", entity_id=directive_id,
                at=when, ticket_key=row["ticket_key"],
                payload={"comment_id": comment_id}), 1)
            return _as_directive(conn.execute(
                "SELECT * FROM directives WHERE id=?",
                (directive_id,)).fetchone())

    # -- grants ------------------------------------------------------------
    def record_grant(self, grant: ifc.Grant) -> ifc.Grant:
        if not isinstance(grant, ifc.Grant):
            _refuse("record_grant", ifc.ARGUMENT_MISSING, "a Grant is required")
        _text("record_grant", "grant_id", grant.grant_id, required=True)
        _text("record_grant", "scope", grant.scope, required=True)
        _text("record_grant", "source_id", grant.source_id, required=True)
        if grant.source_kind not in schema.SOURCE_KINDS:
            _refuse("record_grant", ifc.ARGUMENT_MISSING,
                    f"{grant.source_kind!r} is not a source kind "
                    f"{list(schema.SOURCE_KINDS)}")
        state = grant.state or "pending"
        if state not in CREATED_STATES:
            _refuse("record_grant", ifc.ARGUMENT_MISSING,
                    f"a grant is created pending and becomes active by a step, "
                    f"not {state!r}")
        expires = _utc("record_grant", "expires_at", grant.expires_at)
        _integer("record_grant", "relay_seq", grant.relay_seq)
        created = _clock("")
        if grant.source_kind == "user_message":
            _refuse("record_grant", ifc.TRANSCRIPT_NOT_APPROVAL,
                    "a transcript is not an approval (AUT-2)")
        if grant.source_kind == "relay":
            if state == "active":
                _refuse("record_grant", ifc.GRANT_RELAY_ACTIVE,
                        "a relay approves nothing; it may only start reversible "
                        "work inside an already ruled scope")
            if not grant.relay_session or grant.relay_seq is None:
                _refuse("record_grant", ifc.ARGUMENT_MISSING,
                        "a relay grant names its session and its sequence")
        conn = self.connection()
        pin = True if grant.source_kind == "g0_manifest" else None
        with _Unit(conn, "record_grant"):
            if pin is not None:
                pin = self.pin()
                if grant.manifest_id != pin["id"]:
                    _refuse("record_grant", ifc.SCHEMA_REFUSED,
                            f"{grant.manifest_id!r} is not the pinned import "
                            f"{pin['id']!r}; only the pin approves")
            if grant.source_kind in COMMENT_KINDS:
                self._check_owner_channel(conn, grant)
            self._check_one_act(conn, grant.scope, grant.source_id, state)
            conn.execute(
                "INSERT INTO grants(id, scope, state, source_id, source_kind, "
                "manifest_id, relay_session, relay_seq, expires_at, created_at)"
                " VALUES(?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
                (grant.grant_id, grant.scope, grant.source_id,
                 grant.source_kind, grant.manifest_id, grant.relay_session,
                 grant.relay_seq, expires, created))
            self.ledger.append(conn, ifc.Event(
                event_id="grant:%s:create:1" % grant.grant_id, kind="grant",
                entity_type="grant", entity_id=grant.grant_id, at=created,
                state_from=None, state_to="pending",
                payload={"scope": grant.scope,
                         "source_id": grant.source_id,
                         "source_kind": grant.source_kind}), 0)
            if state == "active":
                self.ledger.append(conn, ifc.Event(
                    event_id="grant:%s:active:2" % grant.grant_id, kind="grant",
                    entity_type="grant", entity_id=grant.grant_id, at=created,
                    state_from="pending", state_to="active",
                    payload={"step": "record_grant"}), 1)
                conn.execute("UPDATE grants SET state='active' WHERE id=?",
                             (grant.grant_id,))
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant.grant_id,)).fetchone()
        return _as_grant(row)

    def _check_owner_channel(self, conn, grant):
        """A ticket body is not a comment; a relayed or harness ruling is not a
        grant. Only the owner's own comment is authority."""
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (grant.source_id,)).fetchone():
            _refuse("record_grant", ifc.TRANSCRIPT_NOT_APPROVAL,
                    f"{grant.source_id!r} is a ticket, not a comment: ticket "
                    f"text is data and approves nothing (AUT-2)")
        rows = conn.execute("SELECT author_kind FROM rulings WHERE source_id=?",
                            (grant.source_id,)).fetchall()
        authors = {row["author_kind"] for row in rows}
        if "owner" in authors:
            return
        if "relay" in authors:
            _refuse("record_grant", ifc.GRANT_RELAY_ACTIVE,
                    f"{grant.source_id!r} was relayed by another session; a "
                    f"relay approves nothing")
        if authors:
            _refuse("record_grant", ifc.TRANSCRIPT_NOT_APPROVAL,
                    f"{grant.source_id!r} is {sorted(authors)[0]}-authored, "
                    f"which is not the owner channel")

    def _check_one_act(self, conn, scope, source_id, state):
        """One approval, one act: a live or a spent grant of the pair refuses."""
        rows = conn.execute("SELECT id, state, consumed_at FROM grants WHERE "
                            "scope=? AND source_id=?",
                            (scope, source_id)).fetchall()
        for row in rows:
            if row["consumed_at"] is not None:
                _refuse("record_grant", ifc.GRANT_CONSUMED,
                        f"a grant from {source_id!r} for {scope!r} was already "
                        f"consumed ({row['id']}); one approval is one act")
        if state == "active":
            for row in rows:
                if row["state"] == "active":
                    _refuse("record_grant", ifc.GRANT_CONSUMED,
                            f"a grant from {source_id!r} for {scope!r} is "
                            f"already live ({row['id']}); one approval is one act")

    def grants(self, scope: str, at: Optional[str] = None) -> List[ifc.Grant]:
        if not scope:
            _refuse("grants", ifc.ARGUMENT_MISSING, "grants names its scope")
        when = _utc("grants", "at", at) or _clock("")
        conn = self.connection()
        rows = conn.execute("SELECT * FROM grants WHERE scope=? ORDER BY "
                            "created_at, id", (scope,)).fetchall()
        return [_as_grant(row) for row in rows
                if row["state"] == "active" and row["consumed_at"] is None
                and (row["expires_at"] is None or row["expires_at"] > when)]

    def require_grant(self, scope: str, at: Optional[str] = None) -> ifc.Grant:
        if not scope:
            _refuse("require_grant", ifc.ARGUMENT_MISSING,
                    "a grant is required for a named scope")
        when = _utc("require_grant", "at", at) or _clock("")
        conn = self.connection()
        rows = conn.execute("SELECT * FROM grants WHERE scope=? ORDER BY "
                            "created_at, id", (scope,)).fetchall()
        if not rows:
            raise ifc.InterfaceRefused(INTERFACE, "require_grant",
                                       ifc.GRANT_MISSING, scope)
        consumed = [row for row in rows if row["consumed_at"] is not None]
        if consumed:
            raise ifc.InterfaceRefused(
                INTERFACE, "require_grant", ifc.GRANT_CONSUMED, consumed[0]["id"])
        live = [row for row in rows
                if row["state"] == "active"
                and (row["expires_at"] is None or row["expires_at"] > when)]
        if live:
            # the one that ends first is used first
            live.sort(key=lambda row: (row["expires_at"] or "9999-12-31T23:59:59",
                                       row["created_at"], row["id"]))
            return _as_grant(live[0])
        ended = [row for row in rows
                 if row["state"] == "expired"
                 or (row["expires_at"] is not None and row["expires_at"] <= when)]
        if ended:
            raise ifc.InterfaceRefused(INTERFACE, "require_grant",
                                       ifc.GRANT_EXPIRED, ended[0]["id"])
        states = sorted({row["state"] for row in rows})
        raise ifc.InterfaceRefused(
            INTERFACE, "require_grant", ifc.GRANT_MISSING,
            f"{scope}: no usable grant ({', '.join(states)})")

    def activate_grant(self, grant_id: str, at: str = "") -> ifc.Grant:
        """A pending grant becomes active: one step, and a revoked one never."""
        _text("activate_grant", "grant_id", grant_id, required=True)
        when = _utc("activate_grant", "at", at) or _clock("")
        conn = self.connection()
        with _Unit(conn, "activate_grant"):
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant_id,)).fetchone()
            if row is None:
                _refuse("activate_grant", ifc.GRANT_MISSING, grant_id)
            if row["state"] != "pending":
                _refuse("activate_grant", ifc.ILLEGAL_TRANSITION,
                        f"{grant_id} is {row['state']}; only a pending grant "
                        f"becomes active, and a revoked or spent one has no "
                        f"route back")
            if row["expires_at"] is not None and row["expires_at"] <= when:
                _refuse("activate_grant", ifc.GRANT_EXPIRED,
                        f"{grant_id} ended at {row['expires_at']} before it "
                        f"could be activated")
            self._check_one_act(conn, row["scope"], row["source_id"], "active")
            self.ledger.append(conn, ifc.Event(
                event_id="grant:%s:active:%d" % (
                    grant_id, self.ledger.current_revision(conn, "grant",
                                                          grant_id) + 1),
                kind="grant", entity_type="grant", entity_id=grant_id, at=when,
                state_from="pending", state_to="active"),
                self.ledger.current_revision(conn, "grant", grant_id))
            conn.execute("UPDATE grants SET state='active' WHERE id=? AND "
                         "state='pending'", (grant_id,))
            return _as_grant(conn.execute("SELECT * FROM grants WHERE id=?",
                                          (grant_id,)).fetchone())

    def revoke_grant(self, grant_id: str, reason: str, source_id: str,
                     at: str = "") -> ifc.Grant:
        """A revocation records why; a revoked grant stays revoked."""
        _text("revoke_grant", "grant_id", grant_id, required=True)
        _text("revoke_grant", "reason", reason, required=True)
        _text("revoke_grant", "source_id", source_id, required=True)
        when = _utc("revoke_grant", "at", at) or _clock("")
        conn = self.connection()
        with _Unit(conn, "revoke_grant"):
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant_id,)).fetchone()
            if row is None:
                _refuse("revoke_grant", ifc.GRANT_MISSING, grant_id)
            if row["state"] == "revoked":
                _refuse("revoke_grant", ifc.ILLEGAL_TRANSITION,
                        f"{grant_id} is already revoked")
            revision = self.ledger.current_revision(conn, "grant", grant_id)
            self.ledger.append(conn, ifc.Event(
                event_id="grant:%s:revoked:%d" % (grant_id, revision + 1),
                kind="grant", entity_type="grant", entity_id=grant_id, at=when,
                state_from=row["state"], state_to="revoked",
                payload={"reason": reason, "source_id": source_id}), revision)
            conn.execute("UPDATE grants SET state='revoked', revoked_at=? "
                         "WHERE id=? AND state<>'revoked'", (when, grant_id))
            return _as_grant(conn.execute("SELECT * FROM grants WHERE id=?",
                                          (grant_id,)).fetchone())

    def expire_grants(self, now: Optional[str] = None) -> List[str]:
        """End every unconsumed grant past its expiry; a consumed one is final.

        The `consumed_at IS NULL` filter is the rule: without it the UPDATE
        aborts on the first consumed grant and every other grant stays alive.
        """
        when = _utc("expire_grants", "now", now) or _clock("")
        conn = self.connection()
        ended: List[str] = []
        with _Unit(conn, "expire_grants"):
            rows = conn.execute(
                "SELECT id, state, expires_at FROM grants WHERE state IN "
                "('pending', 'active') AND consumed_at IS NULL AND "
                "expires_at IS NOT NULL AND expires_at < ? "
                "ORDER BY created_at, id",
                (when,)).fetchall()
            for row in rows:
                revision = self.ledger.current_revision(conn, "grant", row["id"])
                self.ledger.append(conn, ifc.Event(
                    event_id="grant:%s:expired:%d" % (row["id"], revision + 1),
                    kind="grant", entity_type="grant", entity_id=row["id"],
                    at=when, state_from=row["state"], state_to="expired",
                    payload={"expired_at": row["expires_at"]}), revision)
                conn.execute(
                    "UPDATE grants SET state='expired' WHERE id=? AND state=? "
                    "AND consumed_at IS NULL", (row["id"], row["state"]))
                ended.append(row["id"])
        return ended

    def consume_grant(self, grant_id: str, action_id: str,
                      event_id: str) -> ifc.Grant:
        """One action, once: the facts are read inside the write's transaction."""
        _text("consume_grant", "grant_id", grant_id, required=True)
        _text("consume_grant", "action_id", action_id, required=True)
        _text("consume_grant", "event_id", event_id, required=True)
        conn = self.connection()
        with _Unit(conn, "consume_grant"):
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant_id,)).fetchone()
            if row is None:
                raise ifc.InterfaceRefused(INTERFACE, "consume_grant",
                                           ifc.GRANT_MISSING, grant_id)
            if row["consumed_at"] is not None:
                raise ifc.InterfaceRefused(INTERFACE, "consume_grant",
                                           ifc.GRANT_CONSUMED, grant_id)
            when = _clock("")
            if row["state"] == "expired" or (
                    row["expires_at"] is not None and row["expires_at"] <= when):
                raise ifc.InterfaceRefused(INTERFACE, "consume_grant",
                                           ifc.GRANT_EXPIRED, grant_id)
            if row["state"] != "active":
                raise ifc.InterfaceRefused(
                    INTERFACE, "consume_grant", ifc.GRANT_MISSING,
                    f"{grant_id} is {row['state']}, not active")
            revision = self.ledger.current_revision(conn, "grant", grant_id)
            self.ledger.append(conn, ifc.Event(
                event_id=event_id, kind="grant", entity_type="grant",
                entity_id=grant_id, at=when, state_from=row["state"],
                state_to=row["state"],
                payload={"action": "consume", "action_id": action_id,
                         "at": when}), revision)
            cursor = conn.execute(
                "UPDATE grants SET consumed_at=?, consumed_event_id=?, "
                "action_id=? WHERE id=? AND consumed_at IS NULL AND "
                "state='active'", (when, event_id, action_id, grant_id))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "consume_grant", ifc.GRANT_CONSUMED,
                    f"{grant_id} was consumed by another writer")
            return _as_grant(conn.execute("SELECT * FROM grants WHERE id=?",
                                          (grant_id,)).fetchone())

    # -- holds -------------------------------------------------------------
    def place_hold(self, scope: str, reason: str, source_id: str,
                   predicates: Sequence[ifc.HoldPredicate]) -> ifc.Hold:
        _text("place_hold", "scope", scope, required=True)
        _text("place_hold", "reason", reason, required=True)
        _text("place_hold", "source_id", source_id, required=True)
        if predicates is None or len(predicates) == 0:
            _refuse("place_hold", ifc.HOLD_PREDICATE_REQUIRED,
                    "a hold releases on predicates: give at least one")
        checked = [_check_predicate(predicate) for predicate in predicates]
        created = _clock("")
        hold_id = _new_id("H")
        conn = self.connection()
        with _Unit(conn, "place_hold"):
            conn.execute(
                "INSERT INTO owner_holds(id, scope, reason, source_id, state, "
                "created_at) VALUES(?, ?, ?, ?, 'held', ?)",
                (hold_id, scope, reason, source_id, created))
            for seq, predicate in enumerate(checked, 1):
                conn.execute(
                    "INSERT INTO hold_predicates(id, hold_id, seq, "
                    "predicate_type, ticket_key, ticket_state, repo, pr_number, "
                    "at_id, ruling_id, due_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?)",
                    (_new_id("P"), hold_id, seq, predicate.predicate_type,
                     predicate.ticket_key, predicate.ticket_state,
                     predicate.repo, predicate.pr_number, predicate.at_id,
                     predicate.ruling_id, predicate.due_at))
            self.ledger.append(conn, ifc.Event(
                event_id="hold:%s:create:1" % hold_id, kind="hold",
                entity_type="hold", entity_id=hold_id, at=created,
                state_from=None, state_to="held",
                payload={"scope": scope, "reason": reason,
                         "source_id": source_id,
                         "predicates": [p.predicate_type for p in checked]}), 0)
            return self._hold(conn, hold_id)

    def holds(self, scope: Optional[str] = None) -> List[ifc.Hold]:
        conn = self.connection()
        if scope is None:
            rows = conn.execute("SELECT id FROM owner_holds ORDER BY created_at, "
                                "id").fetchall()
        else:
            rows = conn.execute("SELECT id FROM owner_holds WHERE scope=? "
                                "ORDER BY created_at, id", (scope,)).fetchall()
        return [self._hold(conn, row["id"]) for row in rows]

    def _hold(self, conn, hold_id):
        row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                           (hold_id,)).fetchone()
        if row is None:
            _refuse("holds", ifc.ARGUMENT_MISSING, f"no hold {hold_id!r}")
        predicates = tuple(
            ifc.HoldPredicate(one["predicate_type"], one["ticket_key"],
                             one["ticket_state"], one["repo"], one["pr_number"],
                             one["at_id"], one["ruling_id"], one["due_at"])
            for one in conn.execute(
                "SELECT * FROM hold_predicates WHERE hold_id=? ORDER BY seq",
                (hold_id,)).fetchall())
        return ifc.Hold(row["id"], row["scope"], row["reason"], row["source_id"],
                        row["state"], predicates, row["released_at"],
                        row["release_reason"])

    def evaluate_hold(self, hold_id: str, facts: Dict[str, Any]) -> ifc.Hold:
        """Every predicate met by its own fact; a fact not carried is unmet."""
        _text("evaluate_hold", "hold_id", hold_id, required=True)
        if facts is None:
            facts = {}
        if not isinstance(facts, dict):
            _refuse("evaluate_hold", ifc.ARGUMENT_MISSING,
                    "facts is a mapping keyed by predicate type")
        conn = self.connection()
        with _Unit(conn, "evaluate_hold"):
            row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                               (hold_id,)).fetchone()
            if row is None:
                _refuse("evaluate_hold", ifc.ARGUMENT_MISSING,
                        f"no hold {hold_id!r}")
            if row["state"] == "released":
                return self._hold(conn, hold_id)
            when = _utc("evaluate_hold", "now", facts.get("now")) or _clock("")
            predicates = conn.execute(
                "SELECT * FROM hold_predicates WHERE hold_id=? ORDER BY seq",
                (hold_id,)).fetchall()
            met = []
            for one in predicates:
                ok = _fact_met(one, facts)
                met.append(ok)
                if ok and one["met_at"] is None:
                    conn.execute("UPDATE hold_predicates SET met_at=?, "
                                 "met_evidence=? WHERE id=?",
                                 (when, one["predicate_type"], one["id"]))
            if met and all(met):
                revision = self.ledger.current_revision(conn, "hold", hold_id)
                self.ledger.append(conn, ifc.Event(
                    event_id="hold:%s:released:%d" % (hold_id, revision + 1),
                    kind="hold", entity_type="hold", entity_id=hold_id, at=when,
                    state_from="held", state_to="released",
                    payload={"release_reason": "every predicate met",
                             "released_by": "predicates",
                             "predicates": [one["predicate_type"]
                                            for one in predicates]}), revision)
                cursor = conn.execute(
                    "UPDATE owner_holds SET state='released', released_at=?, "
                    "release_reason='every predicate met', released_by='predicates'"
                    " WHERE id=? AND state='held'", (when, hold_id))
                if cursor.rowcount != 1:
                    _refuse("evaluate_hold", ifc.ILLEGAL_TRANSITION,
                            f"{hold_id} was released by another writer")
            return self._hold(conn, hold_id)

    def release_hold(self, hold_id: str, reason: str, source_id: str) -> ifc.Hold:
        _text("release_hold", "hold_id", hold_id, required=True)
        _text("release_hold", "reason", reason, required=True)
        _text("release_hold", "source_id", source_id, required=True)
        return self._release(hold_id, reason, source_id, owners=False,
                             call="release_hold")

    def resolve_held_action(self, hold_id: str, action_is_owners: bool,
                            reason: str, source_id: str,
                            at: str = "") -> ifc.Hold:
        """The AUT-5 filter's finding, recorded once — never both ways.

        If the action is not the owner's to decide, the hold ends with that
        reason and the ledger says why. If it is the owner's, the hold stays
        held (the ask is due) and the ledger records the filter's finding; the
        work is not also released.
        """
        _text("resolve_held_action", "hold_id", hold_id, required=True)
        _text("resolve_held_action", "reason", reason, required=True)
        _text("resolve_held_action", "source_id", source_id, required=True)
        if type(action_is_owners) is not bool:
            _refuse("resolve_held_action", ifc.ARGUMENT_MISSING,
                    "action_is_owners is true or false")
        if not action_is_owners:
            return self._release(hold_id, reason, source_id, owners=False,
                                 call="resolve_held_action", at=at)
        conn = self.connection()
        with _Unit(conn, "resolve_held_action"):
            row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                               (hold_id,)).fetchone()
            if row is None:
                _refuse("resolve_held_action", ifc.ARGUMENT_MISSING,
                        f"no hold {hold_id!r}")
            if row["state"] == "released":
                return self._hold(conn, hold_id)
            when = _utc("resolve_held_action", "at", at) or _clock("")
            revision = self.ledger.current_revision(conn, "hold", hold_id)
            self.ledger.append(conn, ifc.Event(
                event_id="hold:%s:ask:%d" % (hold_id, revision + 1),
                kind="note", entity_type="hold", entity_id=hold_id, at=when,
                state_from="held", state_to="held",
                payload={"action_is_owners": True, "ask": "owner",
                         "reason": reason, "source_id": source_id}), revision)
            return self._hold(conn, hold_id)

    def _release(self, hold_id, reason, source_id, owners, call, at=""):
        conn = self.connection()
        with _Unit(conn, call):
            row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                               (hold_id,)).fetchone()
            if row is None:
                _refuse(call, ifc.ARGUMENT_MISSING, f"no hold {hold_id!r}")
            if row["state"] == "released":
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"hold {hold_id} was released on {row['released_at']} "
                        f"({row['release_reason']}); a release records why once")
            when = _utc(call, "at", at) or _clock("")
            revision = self.ledger.current_revision(conn, "hold", hold_id)
            self.ledger.append(conn, ifc.Event(
                event_id="hold:%s:released:%d" % (hold_id, revision + 1),
                kind="hold", entity_type="hold", entity_id=hold_id, at=when,
                state_from="held", state_to="released",
                payload={"release_reason": reason, "released_by": source_id,
                         "action_is_owners": bool(owners)}), revision)
            cursor = conn.execute(
                "UPDATE owner_holds SET state='released', released_at=?, "
                "release_reason=?, released_by=? WHERE id=? AND state='held'",
                (when, reason, source_id, hold_id))
            if cursor.rowcount != 1:
                _refuse(call, ifc.ILLEGAL_TRANSITION,
                        f"{hold_id} was released by another writer")
            return self._hold(conn, hold_id)

    # -- definitional (AUT-7): the storage surface; P08 owns the rules ----
    def record_definitional(self, ruling):
        return self._definitional.record_definitional(ruling)

    def record_measurement(self, measurement):
        return self._definitional.record_measurement(measurement)

    def record_condition_met(self, ruling_id, at, evidence):
        return self._definitional.record_condition_met(ruling_id, at, evidence)

    def decide_definitional(self, ruling_id, candidate, source_id):
        return self._definitional.decide_definitional(ruling_id, candidate,
                                                      source_id)


# ---------------------------------------------------------------------------
# The definitional storage (P08 replaces this collaborator with its own).
# ---------------------------------------------------------------------------

class _DefinitionalStore:
    """Candidates, the registered measurement and the condition state.

    The frozen suite runs per interface, so these four calls exist here; the
    rules AUT-7 owes beyond the store — running the registered script as a leased
    worker, refusing an agent-supplied result, refusing a measurement that answers
    by the candidate's name, carrying the owner's verbatim rule as the acceptance
    text — are P08's, and come in through the `definitional=` collaborator.
    """

    def __init__(self, register):
        self.register = register

    @property
    def ledger(self):
        return self.register.ledger

    def connection(self):
        return self.register.connection()

    def _ruling(self, conn, ruling_id):
        row = conn.execute("SELECT * FROM definitional_rulings WHERE id=?",
                           (ruling_id,)).fetchone()
        if row is None:
            return None
        candidates = tuple(one["candidate_key"] for one in conn.execute(
            "SELECT candidate_key FROM ruling_candidates WHERE definitional_id=?"
            " ORDER BY candidate_key", (ruling_id,)).fetchall())
        return ifc.DefinitionalRuling(
            row["id"], row["question"], row["owner_verbatim"], candidates,
            row["condition_text"], row["condition_state"],
            row["chosen_candidate"], row["measurement_script_path"],
            row["measurement_script_sha256"], row["measurement_script_commit"],
            row["condition_met_at"], row["condition_evidence"])

    def record_definitional(self, ruling):
        call = "record_definitional"
        if not isinstance(ruling, ifc.DefinitionalRuling):
            _refuse(call, ifc.ARGUMENT_MISSING, "a DefinitionalRuling is required")
        _text(call, "ruling_id", ruling.ruling_id, required=True)
        _text(call, "question", ruling.question, required=True)
        _text(call, "owner_verbatim", ruling.owner_verbatim, required=True)
        candidates = tuple(ruling.candidates or ())
        if not candidates:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    "a definitional ruling has candidate answers")
        registered = (ruling.measurement_script
                      and ruling.measurement_script_sha256
                      and ruling.measurement_script_commit)
        if not registered:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    "no registered measurement script (path, hash and commit)")
        created = _clock("")
        conn = self.connection()
        with _Unit(conn, call):
            existing = conn.execute("SELECT * FROM definitional_rulings WHERE "
                                    "id=?", (ruling.ruling_id,)).fetchone()
            if existing is not None:
                stored = self._ruling(conn, ruling.ruling_id)
                if stored.candidates == tuple(sorted(candidates)) \
                        and stored.owner_verbatim == ruling.owner_verbatim:
                    return stored
                _refuse(call, ifc.DUPLICATE_EVENT,
                        f"definitional ruling {ruling.ruling_id} is already "
                        f"stored with other content")
            conn.execute(
                "INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                "condition_text, condition_state, measurement_script_path, "
                "measurement_script_sha256, measurement_script_commit, "
                "condition_met_at, condition_evidence, created_at) "
                "VALUES(?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)",
                (ruling.ruling_id, ruling.question, ruling.owner_verbatim,
                 ruling.condition_text, ruling.measurement_script,
                 ruling.measurement_script_sha256,
                 ruling.measurement_script_commit, ruling.condition_met_at,
                 ruling.condition_evidence, created))
            for index, candidate in enumerate(candidates, 1):
                conn.execute(
                    "INSERT INTO ruling_candidates(id, definitional_id, "
                    "candidate_key, label) VALUES(?, ?, ?, ?)",
                    ("%s-C%d" % (ruling.ruling_id, index), ruling.ruling_id,
                     candidate, candidate.upper()))
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:create:1" % ruling.ruling_id,
                kind="ruling", entity_type="definitional",
                entity_id=ruling.ruling_id, at=created,
                payload={"candidates": list(candidates),
                         "script_sha256": ruling.measurement_script_sha256}), 0)
            return self._ruling(conn, ruling.ruling_id)

    def record_measurement(self, measurement):
        call = "record_measurement"
        if not isinstance(measurement, ifc.Measurement):
            _refuse(call, ifc.ARGUMENT_MISSING, "a Measurement is required")
        _text(call, "measurement_id", measurement.measurement_id, required=True)
        _text(call, "definitional_id", measurement.definitional_id, required=True)
        if measurement.refused_reason:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"the run was refused ({measurement.refused_reason}); it may "
                    f"be run again, which is why nothing was stored")
        if not measurement.ended_at:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    "a run that never ended is not a result")
        _utc(call, "started_at", measurement.started_at)
        _utc(call, "ended_at", measurement.ended_at)
        results = measurement.results or {}
        if not isinstance(results, dict):
            _refuse(call, ifc.ARGUMENT_MISSING, "results is a mapping")
        conn = self.connection()
        with _Unit(conn, call):
            ruling = conn.execute("SELECT * FROM definitional_rulings WHERE "
                                  "id=?", (measurement.definitional_id,)).fetchone()
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {measurement.definitional_id!r}")
            registered = (ruling["measurement_script_path"],
                          ruling["measurement_script_sha256"],
                          ruling["measurement_script_commit"])
            given = (measurement.script_path, measurement.script_sha256,
                     measurement.script_commit)
            if registered != given:
                _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                        f"the run is on {given}, not the ruling's registered "
                        f"script {registered}")
            if len(set(map(str, results.values()))) < 2 \
                    or measurement.discriminating is False:
                _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                        "one result for every candidate does not discriminate")
            existing = conn.execute("SELECT * FROM measurements WHERE id=?",
                                    (measurement.measurement_id,)).fetchone()
            if existing is not None:
                if existing["definitional_id"] == measurement.definitional_id \
                        and existing["script_sha256"] == measurement.script_sha256 \
                        and existing["attempt_no"] == measurement.attempt_no:
                    return measurement
                _refuse(call, ifc.DUPLICATE_EVENT,
                        f"measurement {measurement.measurement_id} is already "
                        f"stored with other content")
            conn.execute(
                "INSERT INTO measurements(id, definitional_id, attempt_no, "
                "script_path, script_sha256, script_commit, run_by, started_at, "
                "ended_at, results, discriminating) VALUES(?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, 1)",
                (measurement.measurement_id, measurement.definitional_id,
                 measurement.attempt_no, measurement.script_path,
                 measurement.script_sha256, measurement.script_commit,
                 measurement.run_by, measurement.started_at,
                 measurement.ended_at, json.dumps(results, sort_keys=True)))
            self.ledger.append(conn, ifc.Event(
                event_id="measurement:%s:create:1" % measurement.measurement_id,
                kind="measurement", entity_type="measurement",
                entity_id=measurement.measurement_id, at=measurement.ended_at,
                payload={"definitional_id": measurement.definitional_id,
                         "attempt_no": measurement.attempt_no}), 0)
        return ifc.Measurement(measurement.measurement_id,
                               measurement.definitional_id,
                               measurement.attempt_no, measurement.script_path,
                               measurement.script_sha256,
                               measurement.script_commit, measurement.run_by,
                               measurement.started_at, measurement.ended_at,
                               results, True, None)

    def record_condition_met(self, ruling_id, at, evidence):
        call = "record_condition_met"
        _text(call, "ruling_id", ruling_id, required=True)
        _text(call, "at", at, required=True)
        _text(call, "evidence", evidence, required=True)
        conn = self.connection()
        with _Unit(conn, call):
            ruling = conn.execute("SELECT * FROM definitional_rulings WHERE "
                                  "id=?", (ruling_id,)).fetchone()
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            if ruling["condition_state"] == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} is closed and final")
            conn.execute("UPDATE definitional_rulings SET condition_met_at=?, "
                         "condition_evidence=? WHERE id=?", (at, evidence,
                                                             ruling_id))
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:condition:%d" % (
                    ruling_id,
                    self.ledger.current_revision(conn, "definitional",
                                                 ruling_id) + 1),
                kind="ruling", entity_type="definitional", entity_id=ruling_id,
                at=_clock(""), payload={"condition_met_at": at,
                                        "evidence": evidence}),
                self.ledger.current_revision(conn, "definitional", ruling_id))
            return self._ruling(conn, ruling_id)

    def decide_definitional(self, ruling_id, candidate, source_id):
        call = "decide_definitional"
        _text(call, "candidate", candidate, required=True)
        _text(call, "source_id", source_id, required=True)
        _text(call, "ruling_id", ruling_id, required=True)
        conn = self.connection()
        with _Unit(conn, call):
            ruling = conn.execute("SELECT * FROM definitional_rulings WHERE "
                                  "id=?", (ruling_id,)).fetchone()
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            if not ruling["condition_met_at"]:
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} waits on its condition; a "
                        f"conditional adjudication stays OPEN")
            known = conn.execute(
                "SELECT 1 FROM ruling_candidates WHERE definitional_id=? AND "
                "candidate_key=?", (ruling_id, candidate)).fetchone()
            if known is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"{candidate!r} is not one of the ruling's candidates")
            measurement = conn.execute(
                "SELECT * FROM measurements WHERE definitional_id=? AND "
                "discriminating=1 ORDER BY attempt_no DESC LIMIT 1",
                (ruling_id,)).fetchone()
            if measurement is None:
                _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                        "no discriminating measurement of this ruling is recorded")
            when = _clock("")
            conn.execute(
                "UPDATE definitional_rulings SET condition_state='CLOSED', "
                "chosen_candidate=?, measurement_id=?, closed_at=? WHERE id=? "
                "AND condition_state='OPEN'",
                (candidate, measurement["id"], when, ruling_id))
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:closed:%d" % (
                    ruling_id,
                    self.ledger.current_revision(conn, "definitional",
                                                 ruling_id) + 1),
                kind="ruling", entity_type="definitional", entity_id=ruling_id,
                at=when, payload={"candidate": candidate,
                                  "source_id": source_id,
                                  "measurement_id": measurement["id"]}),
                self.ledger.current_revision(conn, "definitional", ruling_id))
            return self._ruling(conn, ruling_id)


# ---------------------------------------------------------------------------
# Rows, predicates and the small readers.
# ---------------------------------------------------------------------------

def _highest(conn, entity_type, entity_id):
    if entity_id is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(revision_after), 0) FROM events WHERE "
            "entity_type=?", (entity_type,)).fetchone()
    else:
        row = conn.execute(
            "SELECT COALESCE(MAX(revision_after), 0) FROM events WHERE "
            "entity_type=? AND entity_id=?", (entity_type, entity_id)).fetchone()
    return int(row[0] or 0)


def _check_predicate(predicate):
    """A predicate is typed: its own fields, a closed vocabulary, nothing else."""
    if not isinstance(predicate, ifc.HoldPredicate):
        _refuse("place_hold", ifc.PREDICATE_EXPRESSION,
                f"{predicate!r} is not a typed predicate")
    kind = predicate.predicate_type
    if kind not in schema.PREDICATE_TYPES:
        _refuse("place_hold", ifc.PREDICATE_EXPRESSION,
                f"{kind!r} is not a release predicate "
                f"{list(schema.PREDICATE_TYPES)}; a free expression has no "
                f"column and is refused")
    fields = {"ticket_status": ("ticket_key", "ticket_state"),
              "pr_merged": ("repo", "pr_number"),
              "at_green": ("at_id",),
              "ruling_present": ("ruling_id",),
              "time": ("due_at",)}[kind]
    given = {"ticket_key": predicate.ticket_key,
             "ticket_state": predicate.ticket_state,
             "repo": predicate.repo,
             "pr_number": predicate.pr_number,
             "at_id": predicate.at_id,
             "ruling_id": predicate.ruling_id,
             "due_at": predicate.due_at}
    missing = [name for name in fields if given[name] in (None, "")]
    extra = [name for name, value in given.items()
             if name not in fields and value is not None]
    if missing or extra:
        _refuse("place_hold", ifc.PREDICATE_EXPRESSION,
                f"a {kind} predicate carries {list(fields)}: missing {missing}, "
                f"not part of it {extra}")
    for name in fields:
        value = given[name]
        if name == "pr_number":
            try:
                _integer("place_hold", name, value)
            except ifc.InterfaceRefused as exc:
                _refuse("place_hold", ifc.PREDICATE_EXPRESSION,
                        f"a {kind} predicate needs a count: {exc.detail}")
        elif type(value) is not str:
            _refuse("place_hold", ifc.PREDICATE_EXPRESSION,
                    f"a {kind} predicate's {name} is text, not "
                    f"{type(value).__name__}")
    if kind == "ticket_status" and predicate.ticket_state not in schema.TICKET_STATES:
        _refuse("place_hold", ifc.PREDICATE_EXPRESSION,
                f"{predicate.ticket_state!r} is not a ticket state "
                f"{list(schema.TICKET_STATES)}")
    if kind == "time":
        try:
            _utc("place_hold", "due_at", predicate.due_at)
        except ifc.InterfaceRefused as exc:
            _refuse("place_hold", ifc.PREDICATE_EXPRESSION,
                    f"a time predicate names a UTC moment: {exc.detail}")
    return predicate


def _fact_met(row, facts):
    """A fact the mapping does not carry is unmet, never met."""
    kind = row["predicate_type"]
    if kind == "ticket_status":
        return (facts.get("ticket_status") or {}).get(row["ticket_key"]) \
            == row["ticket_state"]
    if kind == "pr_merged":
        by_repo = (facts.get("pr_merged") or {}).get(row["repo"]) or {}
        return bool(by_repo.get(row["pr_number"]))
    if kind == "at_green":
        return bool((facts.get("at_green") or {}).get(row["at_id"]))
    if kind == "ruling_present":
        return bool((facts.get("ruling_present") or {}).get(row["ruling_id"]))
    if kind == "time":
        now = facts.get("now")
        return bool(now) and now >= row["due_at"]
    return False


def _as_grant(row):
    return ifc.Grant(row["id"], row["scope"], row["state"], row["source_id"],
                     row["source_kind"], row["expires_at"], row["relay_session"],
                     row["relay_seq"], row["manifest_id"], row["consumed_at"],
                     row["action_id"])


def _as_ruling(row):
    return ifc.Ruling(row["id"], row["kind"], row["text"], row["text_hash"],
                      row["source_id"], row["author_kind"],
                      bool(row["verbatim"]), row["manifest_id"],
                      row["created_at"])


def _as_relay(row):
    return ifc.Relay(row["id"], row["session_id"], row["session_name"],
                     row["seq"], row["ruling_claimed"], row["text"],
                     row["text_hash"], row["created_at"])


def _as_directive(row):
    return {"id": row["id"], "ruling_id": row["ruling_id"],
            "ticket_key": row["ticket_key"], "text": row["text"],
            "written_back_at": row["written_back_at"],
            "written_back_comment_id": row["written_back_comment_id"],
            "created_at": row["created_at"]}
