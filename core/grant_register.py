#!/usr/bin/env python3
"""grant_register — P07: the authority register on control.db (AUT-1, AUT-2).

The register is where authority lives: the owner's rulings, the grants a step
activates, the relays that pass the owner's words on, the owner's holds with
their release predicates, and the directives that reach a ticket. It implements
the frozen `AuthorityRegister` interface (`core/interfaces.py`) on the connection
`Ledger.connection()` hands out, so one store has one open path and the guards
`state_schema` configured (on the shipped connection) are the ones in force.

## One clock

Every time this module writes or compares is UTC, from `utc_now()`, and nothing
it does depends on the machine's local time zone: `expires_at`, `consumed_at`,
`released_at`, `created_at` and the `now` a hold is evaluated against are all
`YYYY-MM-DDTHH:MM:SS` in UTC (4.3a item 6). A clock can be passed in
(`AuthorityRegister(clock=...)`) so a test can stand west or east of UTC.

## One source id

`canonical_source()` is the single function that makes the canonical id of an
approval's source, and every record, compare and lookup goes through it. The
closed list of forms:

| form | canonical id | accepted body | refused with its reason |
|---|---|---|---|
| owner comment | `comment:<host comment id>` | ASCII, no whitespace, no `/ ? # \\`, 1..64 chars, first char alphanumeric; `comment:` prefix optional (stripped and re-applied, so one spelling) | a blank, leading/trailing space, an invisible or format character, a non-ASCII letter, a URL, a transcript form (`transcript:`, `user_message:`, `prompt:`, `steer:`) |
| owner PR review | `review:<host review id>` | the same body rules | the same |
| admission act / G0 pin | `pin:<40-hex sha>` | only the pinned import, and only a scope the pinned manifest lists | any other manifest, any scope it does not list |
| relay | — | never a source (`GRANT_RELAY_ACTIVE`) | — |
| transcript | — | never a source (`TRANSCRIPT_NOT_APPROVAL`) | — |

An id the store knows as something else — a ticket key in any spelling, a relay
(or a session), a hold, a measurement, or a ruling that is not owner-authored —
is not a source, and the refusal names which. A source id that differs from a
stored one only in case is refused too: `github:comment:1` and
`GitHub:comment:1` are one approval.

## One approval, one act

The pair (canonical source, scope) is consumed **once, for ever**. A grant is
created `pending` and becomes `active` by a step (`activate_grant`, which
re-checks the source, the owner channel and the pair inside its transaction, so
something recorded after the grant was created still stops it). `require_grant`
looks for a live, unconsumed grant first and answers `grant_consumed` only when
there is none, so a **new approval** (a new owner comment) for a scope used before
works. A crash between a consume and the act it authorises leaves that approval
spent: the owner gives a new one; no code path reuses a consumed grant.

The expiry sweep filters `consumed_at IS NULL`: a consumed grant is final, and an
unfiltered `UPDATE` aborts on it and leaves every other grant alive. An expiry at
the exact second of the check is past ("`expires_at <= now`").

## What is enforced here, and what is taken on the caller's word

Enforced: one act per approval and per pair; expiry and revocation; the owner
channel by *shape* (a source id that cannot be a comment id is refused, and an id
the store knows as something else is refused); a hold's release predicates come
from a closed vocabulary as typed columns; a directive carries its ruling's text
verbatim; a relayed conflict holds the work that depends on it; the register row
agrees with its ledger event on every read (`require_grant`, `consume_grant`,
`grants`, `holds`), so a direct `UPDATE` that widens a grant or releases a hold is
refused by name.

Taken on the caller's word, with the step that supplies the missing half:

* that a comment the caller names is on the owner channel — under one login
  nothing here can tell the owner from a lane (plan 3.1); P09 captures the author
  of a host message, and S7a holds the store;
* `author_kind` on a ruling: this module stores what it is told and refuses a
  non-owner author as authority; it cannot check the author;
* the `facts` a hold is evaluated against: they must be typed (`at_green is
  True`, a ticket state from the vocabulary, a `now` in UTC), but their *content*
  is the caller's reading of the world, and S7a computes them each tick from the
  ledger and the code host;
* who releases a hold: the source id is checked by the rule above, but the
  release itself is the lead's act (S7a records it; S9 shows it).

## Refusal codes

Every refusal is from `CODES`. A busy store is `LOCK_HELD`, a store that cannot be
read or written (or a row that disagrees with its ledger event) is
`SCHEMA_REFUSED`, and `GRANT_CONSUMED` means the approval or the pair is spent.
The exact frozen-file wish (the interface's documented lists do not carry them) is
in `docs/steps/S2-P07.md`. The definitional calls are P08's (`core/definitional.py`),
reached through `definitional=`.

Stdlib only, Python 3.10.
"""
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import incidents
import interfaces as ifc
import ledger
import state_schema as schema

INTERFACE = "AuthorityRegister"

#: The shape of a 7.1 ruling id: it comes from the pinned manifest, nowhere else.
RULING_71_ID = re.compile(r"D-[0-9]+", re.ASCII)

#: One UTC spelling (4.3a item 6): `YYYY-MM-DDTHH:MM:SS`, no offset, no `Z`.
UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"

#: The entity types whose events are the standing rules a request's revision
#: covers (the register's own rows; the ticket's own events come on top).
STANDING_ENTITIES = ("grant", "hold", "ruling", "relay", "directive", "manifest",
                     "relay_conflict", "definitional", "measurement")

#: The one grant state a caller may ask for at creation: `pending`. `active` is
#: reached by `activate_grant`, a step of its own (one approval, one act).
CREATED_STATES = ("pending", "active")

#: The source kinds that name an owner channel, and their canonical prefix.
SOURCE_PREFIXES = {"owner_comment": "comment", "pr_comment": "review"}
PIN_PREFIX = "pin"

#: Forms that are never an approval, whatever they name.
TRANSCRIPT_FORMS = ("transcript", "user_message", "prompt", "steer", "message")

#: One comment id: ASCII, no whitespace, no URL punctuation, 1..64 characters.
SOURCE_BODY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$", re.ASCII)

_UNIT_COUNTER = [0]


def utc_now():
    """The module's clock: UTC, in the one stored spelling."""
    return datetime.now(timezone.utc).strftime(UTC_FORMAT)


# ---------------------------------------------------------------------------
# Refusals.
# ---------------------------------------------------------------------------

def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _restored(conn, call):
    """The unaccepted restore this store holds, or None (4.3 S2 R11).

    A marker that cannot be read refuses: "no restore" is a fact, not a default.
    """
    import resume
    try:
        marker = resume.restore_state(conn)
    except Exception as exc:
        _refuse(call, getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                f"the restore marker cannot be read: {type(exc).__name__}: {exc}")
    return marker if marker.get("state") == "unaccepted" else None


def _restore_seq(conn, call):
    """(seq, drill, at) of the latest restore event, or (None, None, None)."""
    import resume
    try:
        marker = resume.restore_state(conn)
    except Exception as exc:
        _refuse(call, getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                f"the restore marker cannot be read: {type(exc).__name__}: {exc}")
    if marker.get("state") in (None, "none"):
        return None, None, None
    return (int(marker.get("restored_seq") or 0), marker.get("drill"),
            marker.get("restored_at") or "")


def _source_after(conn, source, restored_seq, restored_at):
    """An owner **ruling** on this source, after the restore in both senses.

    Both conditions, because either alone can be fooled: the ruling's event must
    come after the restore's event (sequence, so no clock can lie about the
    order) **and** its own `created_at` must be later than the restore's time
    (the act's time, which the caller supplies — a wrong value is Detect, like
    everything behind these rules). Only `entity_type='ruling'` counts, and only
    one authored by the owner: a grant event, a `decide_grant` or a second record
    names the same source too and none of them is a new approval.
    """
    rows = conn.execute(
        "SELECT at, payload FROM events WHERE entity_type='ruling' AND "
        "at IS NOT NULL AND seq > ? AND json_extract(payload, '$.source') = ?",
        (int(restored_seq), source)).fetchall()
    for row in rows:
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if body.get("author_kind") != "owner":
            continue
        if str(row["at"]) > str(restored_at):
            return True
    return False


def _named(call, code, detail):
    _refuse(call, code, detail)


def hold_active_grants(store, conn, at, drill_id):
    """Every grant active at this moment is held as OUTCOME_UNKNOWN (R11).

    Runs inside the acceptance's own unit, so the act and the holds are one
    transaction: no grant is usable behind a restore that has been set aside.
    The row and its event carry the same transition, which is what `grants()`
    and `_verified_grant` read.
    """
    when = at if isinstance(at, str) and at.strip() else utc_now()
    rows = conn.execute(
        "SELECT id FROM grants WHERE state='active' AND consumed_at IS NULL "
        "ORDER BY id").fetchall()
    held = []
    for row in rows:
        event_id = "grant:%s:restore:%s" % (row["id"], drill_id)
        if conn.execute("SELECT 1 FROM events WHERE id=?",
                        (event_id,)).fetchone() is not None:
            held.append(str(row["id"]))
            continue
        revision = store.current_revision(conn, "grant", row["id"])
        store.append(conn, ifc.Event(
            event_id=event_id, kind="grant", entity_type="grant",
            entity_id=row["id"], at=when, state_from="active",
            state_to="OUTCOME_UNKNOWN",
            payload={"action": "restore", "drill": drill_id,
                     "reason": "the state behind this grant was restored, so "
                               "whether it was spent cannot be told from this "
                               "store"}), revision)
        changed = conn.execute(
            "UPDATE grants SET state='OUTCOME_UNKNOWN' WHERE id=? AND "
            "state='active'", (row["id"],))
        if changed.rowcount != 1:
            _refuse("accept_restored", ifc.SCHEMA_REFUSED,
                    f"grant {row['id']!r} moved under the hold")
        held.append(str(row["id"]))
    return held


def _store_refusal(call, error):
    """A raw store error, said in words a caller can act on."""
    if isinstance(error, sqlite3.ProgrammingError):
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.ARGUMENT_MISSING,
            "the connection is closed or cannot be used: nothing was read and "
            "nothing was written")
    if isinstance(error, sqlite3.IntegrityError):
        broken = str(error)
        lowered = broken.lower()
        for marker, code, why in (
                ("grant_already_consumed", ifc.GRANT_CONSUMED,
                 "the approval is spent; one approval is one act"),
                ("grant_source_consumed", ifc.GRANT_CONSUMED,
                 "a grant from this source and scope was already consumed; one "
                 "approval is one act"),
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
                ("measurement_not_discriminating",
                 ifc.MEASUREMENT_NOT_DISCRIMINATING,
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
    if "malformed" in lowered or "not a database" in lowered:
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.SCHEMA_REFUSED,
            f"the store is not a store this module can read: {message}")
    return ifc.InterfaceRefused(INTERFACE, call, ifc.SCHEMA_REFUSED,
                                f"the store refused the call: {message}")


class _Unit:
    """One unit of work on the ledger's connection.

    The ledger's own unit is not reused because it maps every store error to a
    `Ledger` refusal; this one names the register and its own codes. The
    semantics are the ledger's: the caller's transaction when there is one (a
    savepoint), `BEGIN IMMEDIATE` when there is not, **success reported only
    after COMMIT returned**, and a refusal rolls the unit back. A COMMIT that
    fails is a refusal: the row the caller thinks it wrote is not there.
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
    """One UTC spelling only; anything else is refused here, before the store.

    The check is `ledger.utc_text`, the one spelling a restore and an acceptance
    are stored in too, so no two callers can disagree about what a moment is.
    """
    try:
        return ledger.utc_text(INTERFACE, call, name, value) or None
    except ifc.InterfaceRefused as exc:
        raise ifc.InterfaceRefused(INTERFACE, call, exc.code, exc.detail) \
            from None


def _integer(call, name, value, minimum=0):
    if value is None:
        return None
    if type(value) is not int or isinstance(value, bool):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{name} must be an integer, not {type(value).__name__}")
    if value < minimum:
        _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is below {minimum}")
    return value


def _new_id(prefix):
    return "%s-%s" % (prefix, uuid.uuid4().hex[:16])


def _readable(conn, sql, args, call):
    """A read that cannot leak a raw sqlite3 error (closed or corrupt store)."""
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error as exc:
        raise _store_refusal(call, exc) from None


# ---------------------------------------------------------------------------
# One source id (round 3: one accepted form, no normalisation).
# ---------------------------------------------------------------------------

#: The forms a source id may take, in full (`re.fullmatch`, ASCII). The accepted
#: text **is** the canonical id: it is stored and compared exactly as given, so
#: there is no second spelling to collide with.
COMMENT_ID = r"[1-9][0-9]{0,19}"
SOURCE_FORMS = {
    "owner_comment": (
        re.compile(r"github:comment:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"github:review_comment:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"github:review:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"bitbucket:comment:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"jira:comment:%s" % COMMENT_ID, re.ASCII),
    ),
    "pr_comment": (
        re.compile(r"github:comment:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"github:review_comment:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"github:review:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"bitbucket:comment:%s" % COMMENT_ID, re.ASCII),
        re.compile(r"jira:comment:%s" % COMMENT_ID, re.ASCII),
    ),
    "g0_manifest": (re.compile(r"pin:[0-9a-f]{40}", re.ASCII),),
}

def _pin_of(conn, call):
    """The pin, as a plain reader, so `canonical_source` can be called anywhere."""
    row = _readable(conn, "SELECT * FROM g0_manifest ORDER BY rowid LIMIT 1",
                    (), call)
    if not row:
        _refuse(call, ifc.SCHEMA_REFUSED,
                "no G0 manifest is recorded, so nothing is approved; a store with "
                "no pin is not the same as 'nothing approved'")
    return _pin_row(conn, row[0], call)


def _pin_row(conn, row, call):
    # AA-4: the newest import event is the pin's latest statement. A legacy
    # import (written before the event carried the paths and the ruling
    # hashes) is filled in by a second import event; reading the oldest would
    # answer the pin without what the fill-in added, while the ledger's own
    # readers (`manifest_files`, `manifest_rulings`) already read the newest.
    events = _readable(conn, "SELECT payload FROM events WHERE "
                             "entity_type='manifest' AND entity_id=? AND "
                             "kind='import' ORDER BY seq DESC LIMIT 1",
                       (row["id"],), call)
    if not events:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"the pinned row {row['id']!r} has no import event: the store is "
                f"not the shape a pin makes")
    try:
        payload = json.loads(events[0][0] or "{}")
    except (TypeError, ValueError) as exc:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"the pin's import event is not readable: {exc}")
    if not isinstance(payload, dict):
        _refuse(call, ifc.SCHEMA_REFUSED, "the pin's event is not an object")
    scopes = payload.get("scopes")
    rulings = payload.get("ruling_hashes")
    for name, found in (("scopes", scopes), ("rulings", rulings)):
        if not isinstance(found, dict) or not found:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"the pin holds no {name}; a pin without them approves "
                    f"nothing and this reader refuses rather than answering an "
                    f"empty answer")
    return {"id": row["id"], "repo": row["repo"], "ref": row["ref"],
            "sha": row["sha"], "pusher": row["pusher"],
            "scopes": dict(scopes), "ruling_hashes": dict(rulings),
            # M-4: the path each scope text was read from; {} for an import
            # from before the paths were stored, and the gate falls back then
            "files": dict(payload.get("files") or {})}


#: Forms that are never an approval, whatever they name, with their own code.
TRANSCRIPT_FORMS = ("transcript", "prompt", "steer", "message", "user_message")


def canonical_source(conn, source_kind, source_id, manifest_id=None, call="record_grant"):
    """The source id as given, if and only if it is one of the accepted forms.

    No normalisation and no list of bad spellings: a text that does not match one
    of `SOURCE_FORMS[source_kind]` in full is not a source id, and the id of a
    ruling, relay, directive, grant, hold, session or measurement in the store is
    never a source either. `source_kind` is checked against the form and is not
    part of the identity: one id with two kinds is one source.
    """
    _text(call, "source_id", source_id, required=True)
    lowered = source_id.lower()
    for form in TRANSCRIPT_FORMS:
        if lowered == form or lowered.startswith(form + ":"):
            _refuse(call, ifc.TRANSCRIPT_NOT_APPROVAL,
                    f"{source_id!r} is a {form} form, not an owner channel id")
    if source_kind == "relay":
        _refuse(call, ifc.GRANT_RELAY_ACTIVE,
                "a relay approves nothing; it may only start reversible work "
                "inside an already ruled scope")
    if source_kind == "user_message":
        _refuse(call, ifc.TRANSCRIPT_NOT_APPROVAL,
                "a transcript is not an approval (AUT-2)")
    forms = SOURCE_FORMS.get(source_kind)
    if forms is None:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{source_kind!r} is not a source kind "
                f"{list(schema.SOURCE_KINDS)}")
    if source_kind == "g0_manifest":
        pin = _pin_of(conn, call)
        if manifest_id != pin["id"]:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"{manifest_id!r} is not the pinned import {pin['id']!r}; "
                    f"only the pin approves")
        source_id = "%s:%s" % (PIN_PREFIX, pin["sha"])
        forms = SOURCE_FORMS["g0_manifest"]
    if not any(form.fullmatch(source_id) for form in forms):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{source_id!r} is not a source id: a source is "
                f"github:comment:N, github:review_comment:N, github:review:N, "
                f"bitbucket:comment:N, jira:comment:N or pin:<40 lower-case "
                f"hex>, and nothing else")
    _refuse_store_id(conn, source_id, call)
    _refuse_case_twin(conn, source_id, call)
    return source_id


def _refuse_store_id(conn, source, call):
    """The id of anything the store holds is not an approval's source."""
    checks = (
        ("rulings", "id", "a ruling"),
        ("relays", "id", "a relay"),
        ("directives", "id", "a directive"),
        ("grants", "id", "a grant"),
        ("owner_holds", "id", "a hold"),
        ("sessions", "sid", "a session"),
        ("relays", "session_id", "a session"),
        ("measurements", "id", "a measurement"),
    )
    for table, column, what in checks:
        row = _readable(conn, "SELECT %s FROM %s WHERE %s=?" % (column, table,
                                                                column),
                        (source,), call)
        if row:
            _refuse(call, ifc.TRANSCRIPT_NOT_APPROVAL,
                    f"{source!r} is the id of {what} in the store; an id the "
                    f"store holds is not an approval's source")


def _refuse_case_twin(conn, source, call):
    """One source in another case is not a second source."""
    forms = [form for group in SOURCE_FORMS.values() for form in group]
    for table, column in (("rulings", "source_id"), ("grants", "source_id"),
                          ("owner_holds", "source_id")):
        rows = _readable(conn, "SELECT %s FROM %s WHERE lower(%s)=lower(?) "
                               "AND %s<>?" % (column, table, column, column),
                         (source, source), call)
        for row in rows:
            stored = row[0]
            # only an accepted source id can have a case twin: a harness word's
            # own origin (a prompt, a transcript) is data, not a source
            if not any(form.fullmatch(stored) for form in forms):
                continue
            _refuse(call, ifc.GRANT_CONSUMED,
                    f"{source!r} is the source {stored!r} in another case; one "
                    f"source is one approval")


def _refuse_source_shaped_id(conn, value, what, call):
    """A new row's own id must not look like an approval source.

    Otherwise the record would block its own source: `_refuse_store_id` refuses
    any id the store holds, so a grant with id `github:comment:300` would make
    the comment `github:comment:300` unusable.
    """
    if value is None:
        return
    forms = [form for group in SOURCE_FORMS.values() for form in group]
    if any(form.fullmatch(value) for form in forms):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{value!r} is the {what} id and also the form of an approval "
                f"source; an id that looks like a source would block it")


def _scope(call, scope):
    """A scope is exact: ASCII, no blank at either end, no double blank."""
    _text(call, "scope", scope, required=True)
    if any(ord(character) > 0x7E for character in scope):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"the scope {scope!r} carries a character that is not ASCII")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in scope):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"the scope {scope!r} carries a control character")
    if scope != scope.strip():
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"the scope {scope!r} has a blank at one end")
    if "  " in scope:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"the scope {scope!r} carries a double blank")
    return scope


def _refuse_scope_twin(conn, scope, call):
    """Two scopes equal when case is folded are one scope: the second is named."""
    for table in ("grants", "owner_holds"):
        rows = _readable(conn, "SELECT DISTINCT scope FROM %s WHERE "
                               "lower(scope)=lower(?) AND scope<>?" % table,
                         (scope, scope), call)
        if rows:
            _refuse(call, ifc.DUPLICATE_EVENT,
                    f"the scope {scope!r} is {rows[0][0]!r} in another case; one "
                    f"scope is one scope")


# ---------------------------------------------------------------------------
# The register.
# ---------------------------------------------------------------------------

class AuthorityRegister:
    """`AuthorityRegister` on the real store (AUT-1, AUT-2, and AUT-7's storage).

    `authority` is the `Ledger` (or anything that hands out the migrated
    connection); `definitional` is an optional collaborator for the four
    definitional calls — `P08`'s `core/definitional.py` passes one there, so those
    rules live in one place and there is still one store. `clock` is the module's
    UTC clock (a test may pass one to stand in another time zone).
    """

    service = INTERFACE

    def __init__(self, authority, definitional=None, clock=None):
        if not hasattr(authority, "connection"):
            raise TypeError("the register needs a ledger to share its connection")
        self.ledger = authority
        self._clock = clock or utc_now
        if definitional is None:
            import definitional as definitional_module   # P08, lazily: no cycle
            definitional = definitional_module.Definitional(self)
        self._definitional = definitional

    # -- the store and the clock -------------------------------------------
    def connection(self):
        return self.ledger.connection()

    def now(self):
        """The register's clock, in the one stored spelling (UTC)."""
        return self._clock()

    def contract_seed(self):
        return {}

    def incident_close_channel(self) -> Dict[str, Any]:
        """CARRY (S1b): the incident close channel, as `possible`, not refused."""
        return {
            "channel": "incident_close",
            "assurance": incidents.OWNER_CHANNEL_ASSURANCE,
            "basis": ("the role a close takes is a string the caller supplies "
                      "(core/incidents.py); under one login nothing tells an "
                      "agent's close from the owner's"),
            "refusal": None,
        }

    # -- the revision a request carries (LED-2 R24) ------------------------
    def revision(self, ticket_key: Optional[str] = None) -> int:
        """The ledger's own sequence for this ticket and the standing rules.

        A count of the ledger's events, not a maximum per entity: every accepted
        write — a hold, a revocation, a second ruling on one entity — moves it.
        """
        conn = self.connection()
        if ticket_key is not None:
            _text("revision", "ticket_key", ticket_key, required=True)
        total = 0
        if ticket_key is not None:
            total += _highest_seq(conn, "ticket", ticket_key, "revision")
        for entity in STANDING_ENTITIES:
            total += _highest_seq(conn, entity, None, "revision")
        return int(total)

    # -- the pin (AUT-2 R21) ----------------------------------------------
    def pin(self) -> Dict[str, Any]:
        """The G0 manifest blob that approves, or a refusal — never `{}`."""
        return _pin_of(self.connection(), "pin")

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
        when = _utc("import_rulings", "at", at) or self.now()
        conn = self.connection()
        with _Unit(conn, "import_rulings"):
            return self._import_rulings(conn, manifest, when, manifest_id)

    def _import_rulings(self, conn, manifest, at, manifest_id):
        pin = _pin_of(conn, "import_rulings")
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
        source = "%s:%s" % (PIN_PREFIX, pin["sha"])
        stored = []
        for ruling_id in sorted(offered):
            row = conn.execute("SELECT * FROM rulings WHERE id=?",
                               (ruling_id,)).fetchone()
            if row is not None:
                if row["text_hash"] != digests[ruling_id] \
                        or row["manifest_id"] != pin["id"]:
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
                (ruling_id, offered[ruling_id], digests[ruling_id], source,
                 pin["id"], at))
            self.ledger.append(conn, ifc.Event(
                event_id="ruling:%s:import:1" % ruling_id, kind="ruling",
                entity_type="ruling", entity_id=ruling_id, at=at,
                payload={"manifest_id": pin["id"], "sha": pin["sha"],
                         "text_hash": digests[ruling_id],
                         "source": source}), 0)
            stored.append(_as_ruling(conn.execute(
                "SELECT * FROM rulings WHERE id=?", (ruling_id,)).fetchone()))
        return stored

    # -- rulings, relays and directives -----------------------------------
    def record_ruling(self, ruling: ifc.Ruling) -> ifc.Ruling:
        if not isinstance(ruling, ifc.Ruling):
            _refuse("record_ruling", ifc.ARGUMENT_MISSING, "a Ruling is required")
        _text("record_ruling", "ruling_id", ruling.ruling_id, required=True)
        _refuse_source_shaped_id(self.connection(), ruling.ruling_id, "ruling",
                                 "record_ruling")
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
        when = _utc("record_ruling", "created_at", ruling.created_at)
        if not when:
            seq, drill, _at = _restore_seq(self.connection(), "record_ruling")
            if seq is not None:
                _refuse("record_ruling", ifc.ARGUMENT_MISSING,
                        f"the store was restored ({drill}): a ruling recorded "
                        f"now carries the created_at of its own act, or it could "
                        f"pass for an approval that predates the restore")
            when = self.now()
        # the stored hash is always the text's own: a hash the caller supplies is
        # a cache, never authority (AUT-2: the object that counts is the text)
        digest = ledger.text_hash(ruling.text)
        conn = self.connection()
        with _Unit(conn, "record_ruling"):
            if ruling.manifest_id is not None:
                pin = _pin_of(conn, "record_ruling")
                if ruling.manifest_id != pin["id"]:
                    _refuse("record_ruling", ifc.SCHEMA_REFUSED,
                            f"{ruling.manifest_id!r} is not the pinned import; "
                            f"only the pin approves a ruling")
                if pin["ruling_hashes"].get(ruling.ruling_id) != digest:
                    _refuse("record_ruling", ifc.SCHEMA_REFUSED,
                            f"ruling {ruling.ruling_id} is not the text the pin "
                            f"approved")
                source = "%s:%s" % (PIN_PREFIX, pin["sha"])
            else:
                reserved = self._reserved_ruling_ids(conn)
                if ruling.ruling_id in reserved:
                    _refuse("record_ruling", ifc.SCHEMA_REFUSED,
                            f"{ruling.ruling_id!r} is a 7.1 ruling: it comes from "
                            f"the pinned manifest and from nowhere else")
                if RULING_71_ID.fullmatch(ruling.ruling_id) \
                        and ruling.author_kind != "owner":
                    _refuse("record_ruling", ifc.SCHEMA_REFUSED,
                            f"{ruling.ruling_id!r} has the 7.1 form (D-<n>) and "
                            f"is {ruling.author_kind}-authored: only the owner's "
                            f"own ruling may take that form")
                if ruling.author_kind == "owner":
                    source = canonical_source(conn, "owner_comment",
                                              ruling.source_id,
                                              call="record_ruling")
                else:
                    # a relayed or harness word names its true origin (a prompt,
                    # a transcript) in its own row and is never an approval source
                    _text("record_ruling", "source_id", ruling.source_id,
                          required=True)
                    source = ruling.source_id
            row = conn.execute("SELECT * FROM rulings WHERE id=?",
                               (ruling.ruling_id,)).fetchone()
            if row is not None:
                if row["text_hash"] == digest and row["kind"] == ruling.kind \
                        and row["author_kind"] == ruling.author_kind:
                    return _as_ruling(row)
                _refuse("record_ruling", ifc.DUPLICATE_EVENT,
                        f"ruling {ruling.ruling_id} is already stored with other "
                        f"content")
            conn.execute(
                "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
                "author_kind, verbatim, manifest_id, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ruling.ruling_id, ruling.kind, ruling.text, digest, source,
                 ruling.author_kind, int(bool(ruling.verbatim)),
                 ruling.manifest_id, when))
            self.ledger.append(conn, ifc.Event(
                event_id="ruling:%s:create:1" % ruling.ruling_id, kind="ruling",
                entity_type="ruling", entity_id=ruling.ruling_id, at=when,
                payload={"kind": ruling.kind, "author_kind": ruling.author_kind,
                         "text_hash": digest, "source": source,
                         "manifest_id": ruling.manifest_id}), 0)
        return ifc.Ruling(ruling.ruling_id, ruling.kind, ruling.text, digest,
                          source, ruling.author_kind, ruling.verbatim,
                          ruling.manifest_id, when)

    def _reserved_ruling_ids(self, conn):
        """The 7.1 ids, when a pin exists: they come from the pin, not a lane."""
        row = conn.execute("SELECT * FROM g0_manifest ORDER BY rowid LIMIT 1"
                           ).fetchone()
        if row is None:
            return frozenset()
        return frozenset(_pin_row(conn, row, "record_ruling")["ruling_hashes"])

    def record_relay(self, relay: ifc.Relay) -> ifc.Relay:
        if not isinstance(relay, ifc.Relay):
            _refuse("record_relay", ifc.ARGUMENT_MISSING, "a Relay is required")
        _text("record_relay", "relay_id", relay.relay_id, required=True)
        _refuse_source_shaped_id(self.connection(), relay.relay_id, "relay",
                                 "record_relay")
        _text("record_relay", "session_id", relay.session_id, required=True)
        _text("record_relay", "ruling_claimed", relay.ruling_claimed,
              required=True)
        _text("record_relay", "text", relay.text, required=True)
        _integer("record_relay", "seq", relay.seq)
        when = _utc("record_relay", "created_at", relay.created_at) or self.now()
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
                 relay.seq, relay.ruling_claimed, relay.text, digest, when))
            self.ledger.append(conn, ifc.Event(
                event_id="relay:%s:create:1" % relay.relay_id, kind="session",
                entity_type="relay", entity_id=relay.relay_id, at=when,
                payload={"session_id": relay.session_id,
                         "session_name": relay.session_name, "seq": relay.seq,
                         "ruling_claimed": relay.ruling_claimed,
                         "text_hash": digest}), 0)
            # one ruling, two words: the work that depends on it is held
            winner = self._resolved_winner(conn, relay.ruling_claimed)
            if winner is not None and winner == digest:
                other = None          # the owner's side already said this
            else:
                other = conn.execute(
                    "SELECT * FROM relays WHERE ruling_claimed=? AND text_hash<>?"
                    " ORDER BY created_at, id LIMIT 1",
                    (relay.ruling_claimed, digest)).fetchone()
            if other is not None:
                conflict_id = _new_id("RC")
                conn.execute(
                    "INSERT INTO relay_conflicts(id, ruling_claimed, relay_a, "
                    "relay_b, state, created_at) VALUES(?, ?, ?, ?, 'open', ?)",
                    (conflict_id, relay.ruling_claimed, other["id"],
                     relay.relay_id, when))
                self.ledger.append(conn, ifc.Event(
                    event_id="relay-conflict:%s:open:1" % conflict_id,
                    kind="hold", entity_type="relay_conflict",
                    entity_id=conflict_id, at=when,
                    payload={"ruling_claimed": relay.ruling_claimed,
                             "relay_a": other["id"],
                             "relay_b": relay.relay_id}), 0)
        return ifc.Relay(relay.relay_id, relay.session_id, relay.session_name,
                         relay.seq, relay.ruling_claimed, relay.text, digest,
                         when)

    def relays(self, ruling_claimed: Optional[str] = None) -> List[ifc.Relay]:
        conn = self.connection()
        rows = _readable(conn, "SELECT * FROM relays ORDER BY created_at, id", (),
                         "relays")
        everything = [_as_relay(row) for row in rows]
        if ruling_claimed is None:
            return everything
        return [one for one in everything if one.ruling_claimed == ruling_claimed]

    def conflicts(self, open_only: bool = True) -> List[Dict[str, Any]]:
        """Every conflict, verified against its events first, then the filter."""
        conn = self.connection()
        self._refuse_orphan_conflicts()
        rows = _readable(conn, "SELECT * FROM relay_conflicts ORDER BY "
                               "created_at, id", (), "conflicts")
        for row in rows:
            _verified_conflict(conn, row, "conflicts")
        if open_only:
            rows = [row for row in rows if row["state"] == "open"]
        return [dict(row) for row in rows]

    def _refuse_orphan_conflicts(self):
        orphans = _readable(self.connection(),
                            "SELECT entity_id FROM events WHERE "
                            "entity_type='relay_conflict' AND entity_id NOT IN "
                            "(SELECT id FROM relay_conflicts) GROUP BY entity_id",
                            (), "conflicts")
        if orphans:
            _refuse("conflicts", ifc.SCHEMA_REFUSED,
                    "the ledger holds a relay-conflict event whose row is gone "
                    f"({[row[0] for row in orphans[:3]]}); the work that depends "
                    f"on that ruling is held, not free")

    def relay_conflict_for(self, ruling_claimed: str) -> bool:
        """Is the work that depends on this ruling held?

        Every conflict row is compared with its events before the ruling filter:
        a conflict whose `ruling_claimed`, relays or state were changed behind the
        register's back is refused by name; a `resolved` row without the owner's
        resolution event is refused too.
        """
        _text("relay_conflict_for", "ruling_claimed", ruling_claimed,
              required=True)
        conn = self.connection()
        self._refuse_orphan_conflicts()
        rows = _readable(conn, "SELECT * FROM relay_conflicts", (),
                         "relay_conflict_for")
        open_here = False
        for row in rows:
            _verified_conflict(conn, row, "relay_conflict_for")
            if row["ruling_claimed"] == ruling_claimed and row["state"] == "open":
                open_here = True
        return open_here

    def _resolved_winner(self, conn, ruling_claimed):
        """The text hash of the side an owner's resolution said holds, or None."""
        rows = conn.execute(
            "SELECT payload FROM events WHERE entity_type='relay_conflict' AND "
            "kind='hold' ORDER BY seq DESC").fetchall()
        for row in rows:
            payload = _payload(row)
            if payload.get("ruling_claimed") == ruling_claimed \
                    and payload.get("holds_text_hash"):
                return payload["holds_text_hash"]
        return None

    def _relay_hash(self, conn, relay_id):
        row = conn.execute("SELECT text_hash FROM relays WHERE id=?",
                           (relay_id,)).fetchone()
        return row[0] if row is not None else None

    def resolve_conflict(self, conflict_id: str, holding_relay_id: str,
                         source_id: str, reason: str,
                         at: str = "") -> Dict[str, Any]:
        """Close a relay conflict: which side holds, by the owner's word.

        The owner source is checked by the same rule as an approval
        (`canonical_source`), the holding side must be one of the two relays the
        conflict names, the reason is required, and the resolution is itself a
        ledger event.
        """
        _text("resolve_conflict", "conflict_id", conflict_id, required=True)
        _text("resolve_conflict", "holding_relay_id", holding_relay_id,
              required=True)
        _text("resolve_conflict", "source_id", source_id, required=True)
        _text("resolve_conflict", "reason", reason, required=True)
        when = _utc("resolve_conflict", "at", at) or self.now()
        conn = self.connection()
        with _Unit(conn, "resolve_conflict"):
            row = conn.execute("SELECT * FROM relay_conflicts WHERE id=?",
                               (conflict_id,)).fetchone()
            if row is None:
                _refuse("resolve_conflict", ifc.ARGUMENT_MISSING,
                        f"no relay conflict {conflict_id!r}")
            if row["state"] == "resolved":
                _refuse("resolve_conflict", ifc.ILLEGAL_TRANSITION,
                        f"relay conflict {conflict_id} was resolved on "
                        f"{row['resolved_at']}")
            if holding_relay_id not in (row["relay_a"], row["relay_b"]):
                _refuse("resolve_conflict", ifc.ARGUMENT_MISSING,
                        f"{holding_relay_id!r} is not one of the relays of "
                        f"conflict {conflict_id} "
                        f"({row['relay_a']!r}, {row['relay_b']!r})")
            source = canonical_source(conn, "owner_comment", source_id,
                                      call="resolve_conflict")
            _check_owner_channel(conn, source, "resolve_conflict")
            conn.execute(
                "UPDATE relay_conflicts SET state='resolved', resolved_at=?, "
                "resolution_source_id=? WHERE id=? AND state='open'",
                (when, source, conflict_id))
            revision = self.ledger.current_revision(conn, "relay_conflict",
                                                    conflict_id)
            self.ledger.append(conn, ifc.Event(
                event_id="relay-conflict:%s:resolved:%d" % (conflict_id,
                                                            revision + 1),
                kind="hold", entity_type="relay_conflict",
                entity_id=conflict_id, at=when,
                payload={"ruling_claimed": row["ruling_claimed"],
                         "holds": holding_relay_id, "reason": reason,
                         "source": source,
                         "holds_text_hash": self._relay_hash(conn,
                                                            holding_relay_id)}),
                revision)
            return dict(conn.execute("SELECT * FROM relay_conflicts WHERE id=?",
                                     (conflict_id,)).fetchone())

    def record_directive(self, ruling_id: str, text: str,
                         ticket_key: Optional[str] = None,
                         at: str = "") -> Dict[str, Any]:
        """A directive is an owner ruling carried verbatim, never ticket text."""
        _text("record_directive", "ruling_id", ruling_id, required=True)
        _text("record_directive", "text", text, required=True)
        when = _utc("record_directive", "at", at) or self.now()
        conn = self.connection()
        with _Unit(conn, "record_directive"):
            ruling = conn.execute("SELECT * FROM rulings WHERE id=?",
                                  (ruling_id,)).fetchone()
            if ruling is None:
                _refuse("record_directive", ifc.ARGUMENT_MISSING,
                        f"no owner ruling {ruling_id!r}: ticket text is data and "
                        f"creates no directive")
            if ruling["author_kind"] != "owner":
                _refuse("record_directive", ifc.ARGUMENT_MISSING,
                        f"ruling {ruling_id} is {ruling['author_kind']}-authored; "
                        f"only the owner's ruling becomes a directive")
            if ledger.text_hash(text) != ruling["text_hash"]:
                _refuse("record_directive", ifc.ARGUMENT_MISSING,
                        "a directive carries its ruling's text, not other words")
            events = conn.execute("SELECT * FROM events WHERE entity_type='ruling'"
                                  " AND entity_id=? ORDER BY seq",
                                  (ruling_id,)).fetchall()
            if not events:
                _refuse("record_directive", ifc.SCHEMA_REFUSED,
                        f"ruling {ruling_id!r} has no ledger event: the row is "
                        f"not the register's")
            recorded = _payload(events[0]).get("text_hash")
            if recorded != ruling["text_hash"]:
                _refuse("record_directive", ifc.SCHEMA_REFUSED,
                        f"ruling {ruling_id!r}: its row hashes to "
                        f"{ruling['text_hash']!r} but its ledger event says "
                        f"{recorded!r}")
            directive_id = _new_id("DIR")
            conn.execute(
                "INSERT INTO directives(id, ruling_id, ticket_key, text, "
                "created_at) VALUES(?, ?, ?, ?, ?)",
                (directive_id, ruling_id, ticket_key, text, when))
            self.ledger.append(conn, ifc.Event(
                event_id="directive:%s:create:1" % directive_id, kind="ruling",
                entity_type="directive", entity_id=directive_id, at=when,
                ticket_key=ticket_key, payload={"ruling_id": ruling_id,
                                                "text_hash": ruling["text_hash"]}),
                0)
            return _as_directive(conn.execute(
                "SELECT * FROM directives WHERE id=?",
                (directive_id,)).fetchone())

    def directives(self, ticket_key: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self.connection()
        if ticket_key is None:
            rows = _readable(conn, "SELECT * FROM directives ORDER BY created_at,"
                                   " id", (), "directives")
        else:
            rows = _readable(conn, "SELECT * FROM directives WHERE ticket_key=? "
                                   "ORDER BY created_at, id", (ticket_key,),
                             "directives")
        return [_as_directive(row) for row in rows]

    def directives_from_source(self, ticket_key: str,
                               source_id: str) -> List[Dict[str, Any]]:
        """The directive rows one owner comment (its register source) made on a ticket."""
        rows = _readable(
            self.connection(),
            "SELECT d.* FROM directives d JOIN rulings r ON r.id=d.ruling_id "
            "WHERE d.ticket_key=? AND r.source_id=? ORDER BY d.created_at, d.id",
            (ticket_key, source_id), "directives_from_source")
        return [_as_directive(row) for row in rows]

    def directive_tickets_from_source(self, source_id: str) -> List[str]:
        """Every ticket one owner comment's directive rows name, sorted."""
        rows = _readable(
            self.connection(),
            "SELECT DISTINCT d.ticket_key FROM directives d JOIN rulings r "
            "ON r.id=d.ruling_id WHERE r.source_id=? ORDER BY d.ticket_key",
            (source_id,), "directive_tickets_from_source")
        return [str(row["ticket_key"]) for row in rows
                if str(row["ticket_key"] or "")]

    def superseded_directives(self) -> frozenset:
        """The ids of directives a newer row of the same comment replaced."""
        rows = _readable(
            self.connection(),
            "SELECT entity_id FROM events WHERE entity_type='directive' AND "
            "id LIKE 'directive:%:superseded:%'", (),
            "superseded_directives")
        return frozenset(str(row["entity_id"]) for row in rows)

    def current_directives(self,
                           ticket_key: Optional[str] = None) -> List[Dict[str, Any]]:
        """The directives that stand: every row no newer row of its comment replaced."""
        gone = self.superseded_directives()
        return [row for row in self.directives(ticket_key)
                if row["id"] not in gone]

    def supersede_directive(self, directive_id: str, by,
                            at: str = "") -> Dict[str, Any]:
        """One directive replaced by the newer rows of the same owner comment.

        An edited comment keeps its comment id but changes a line's words, so the
        new row (whose ruling id carries the line's own hash) replaces the old one
        **by name**: this event names the replacing row(s), the old row stays as
        history, and neither the gate nor the write-back treats it as live.
        """
        _text("supersede_directive", "directive_id", directive_id, required=True)
        replacements = [str(one) for one in (by if isinstance(by, (list, tuple))
                                             else (by,)) if str(one or "")]
        if not replacements:
            _refuse("supersede_directive", ifc.ARGUMENT_MISSING,
                    "a replacement directive id is required")
        when = _utc("supersede_directive", "at", at) or self.now()
        conn = self.connection()
        with _Unit(conn, "supersede_directive"):
            row = conn.execute("SELECT * FROM directives WHERE id=?",
                               (directive_id,)).fetchone()
            if row is None:
                _refuse("supersede_directive", ifc.ARGUMENT_MISSING,
                        f"no directive {directive_id!r}")
            for one in replacements:
                if conn.execute("SELECT 1 FROM directives WHERE id=?",
                                (one,)).fetchone() is None:
                    _refuse("supersede_directive", ifc.ARGUMENT_MISSING,
                            f"no replacement directive {one!r}")
            event_id = "directive:%s:superseded:1" % directive_id
            if conn.execute("SELECT 1 FROM events WHERE id=?",
                            (event_id,)).fetchone() is not None:
                return _as_directive(conn.execute(
                    "SELECT * FROM directives WHERE id=?",
                    (directive_id,)).fetchone())
            revision = self.ledger.current_revision(conn, "directive",
                                                    directive_id)
            self.ledger.append(conn, ifc.Event(
                event_id=event_id, kind="ruling", entity_type="directive",
                entity_id=directive_id, at=when, ticket_key=row["ticket_key"],
                payload={"by": sorted(set(replacements))}), revision)
            return _as_directive(conn.execute(
                "SELECT * FROM directives WHERE id=?",
                (directive_id,)).fetchone())

    def unwritten_directives(self,
                             ticket_key: Optional[str] = None) -> List[Dict[str, Any]]:
        """The directives a dispatch must write back to their ticket first.

        A directive a newer row replaced is history, not an unwritten duty: the
        current rows are what the gate and the write-back read.
        """
        return [row for row in self.current_directives(ticket_key)
                if row["written_back_at"] is None]

    def mark_directive_written_back(self, directive_id: str, comment_id: str,
                                   at: str = "") -> Dict[str, Any]:
        _text("mark_directive_written_back", "directive_id", directive_id,
              required=True)
        _text("mark_directive_written_back", "comment_id", comment_id,
              required=True)
        when = _utc("mark_directive_written_back", "at", at) or self.now()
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
        _refuse_source_shaped_id(self.connection(), grant.grant_id, "grant",
                                 "record_grant")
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
        conn = self.connection()
        when = self.now()
        with _Unit(conn, "record_grant"):
            _scope("record_grant", grant.scope)
            source = self._source(conn, grant, "record_grant")
            if grant.source_kind == "g0_manifest":
                pin = _pin_of(conn, "record_grant")
                if grant.scope not in pin["scopes"]:
                    _refuse("record_grant", ifc.SCHEMA_REFUSED,
                            f"the pin approves the twelve step scopes "
                            f"{sorted(pin['scopes'])}; {grant.scope!r} is not one "
                            f"of them")
            else:
                _refuse_scope_twin(conn, grant.scope, "record_grant")
                _check_owner_channel(conn, source, "record_grant")
            self._check_one_act(conn, grant.scope, source, "record_grant")
            self._check_source_after_restore(conn, source, "record_grant",
                                             grant.source_kind)
            conn.execute(
                "INSERT INTO grants(id, scope, state, source_id, source_kind, "
                "manifest_id, relay_session, relay_seq, expires_at, created_at)"
                " VALUES(?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
                (grant.grant_id, grant.scope, source, grant.source_kind,
                 grant.manifest_id, grant.relay_session, grant.relay_seq,
                 expires, when))
            self.ledger.append(conn, ifc.Event(
                event_id="grant:%s:create:1" % grant.grant_id, kind="grant",
                entity_type="grant", entity_id=grant.grant_id, at=when,
                state_from=None, state_to="pending",
                payload={"scope": grant.scope, "source_id": source,
                         "source_kind": grant.source_kind,
                         "expires_at": expires}), 0)
            if state == "active":
                self.ledger.append(conn, ifc.Event(
                    event_id="grant:%s:active:2" % grant.grant_id, kind="grant",
                    entity_type="grant", entity_id=grant.grant_id, at=when,
                    state_from="pending", state_to="active",
                    payload={"step": "record_grant"}), 1)
                conn.execute("UPDATE grants SET state='active' WHERE id=?",
                             (grant.grant_id,))
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant.grant_id,)).fetchone()
        return _as_grant(row)

    def _source(self, conn, grant, call):
        """The canonical source of this grant, re-checked on every use."""
        return canonical_source(conn, grant.source_kind, grant.source_id,
                                manifest_id=grant.manifest_id, call=call)

    def _check_one_act(self, conn, scope, source, call):
        """A live grant of the pair, then a spent or a held one: one act.

        The comparison is case-insensitive on purpose: `github:comment:1` and
        `GitHub:comment:1` are one comment, so a second spelling of a spent or
        live approval is refused, not recorded as a new one. A **held** row
        (OUTCOME_UNKNOWN, after a restore) is refused by name too: the question
        is which act that approval was, and a second record cannot answer it.
        """
        rows = conn.execute("SELECT id, source_id, state, consumed_at FROM grants"
                            " WHERE scope=? AND lower(source_id)=lower(?)",
                            (scope, source)).fetchall()
        for row in rows:
            if row["source_id"] != source:
                _refuse(call, ifc.GRANT_CONSUMED,
                        f"{source!r} is the approval {row['source_id']!r} in "
                        f"another case; one comment is one approval")
            if row["state"] == "OUTCOME_UNKNOWN":
                # a held row could already be spent; the code callers handle,
                # and the text says which question only decide_grant answers
                _refuse(call, ifc.GRANT_CONSUMED,
                        f"{scope!r} from {source!r} is held ({row['id']}) since a "
                        f"restore: decide_grant({row['id']!r}, "
                        f"'active'|'revoked', actor, reason) settles it, a second "
                        f"record does not")
            if row["state"] == "active" and row["consumed_at"] is None:
                _refuse(call, ifc.GRANT_CONSUMED,
                        f"a live grant {row['id']!r} already authorises "
                        f"{scope!r} from {source!r}; one approval is one act")
        for row in rows:
            if row["consumed_at"] is not None:
                _refuse(call, ifc.GRANT_CONSUMED,
                        f"the approval {source!r} for {scope!r} was spent "
                        f"({row['id']}); a new approval is a new owner comment")

    def _check_source_after_restore(self, conn, source, call, source_kind=None):
        """In a restored store an approval is usable only from a later act.

        The store cannot tell an approval it already acted on from one the
        restore removed, so the only source it can vouch for is an **owner
        ruling** recorded after the restore whose own `created_at` is later than
        it. Anything else (an old comment re-recorded, a second record, a
        `decide_grant`) is refused by name, with the ways out. A pin is not an
        approval at all — it approves scopes — so its refusal names the owner's
        own comment for that scope instead of a ruling of the pin (r6, point 5).
        """
        seq, drill, at = _restore_seq(conn, call)
        if seq is None:
            return
        if _source_after(conn, source, seq, at):
            return
        if source_kind == "g0_manifest":
            _refuse(call, ifc.GRANT_CONSUMED,
                    f"the store was restored ({drill}) and the pin "
                    f"{source!r} cannot approve this scope again: it approves "
                    f"scopes, never an act after a restore. The way out is an "
                    f"owner comment for this scope, recorded as a ruling with "
                    f"the comment's own created_at, then a grant from that "
                    f"comment")
        _refuse(call, ifc.GRANT_CONSUMED,
                f"the store was restored ({drill}) and the source act "
                f"{source!r} is not an owner ruling later than it: a grant from "
                f"it could be one the restore already spent. Two ways out: "
                f"decide_grant a held row of that source, or a new comment of the "
                f"owner (record its ruling with its own created_at)")

    def grant(self, grant_id: str) -> ifc.Grant:
        """One grant by its id, checked against its ledger events."""
        _text("grant", "grant_id", grant_id, required=True)
        conn = self.connection()
        row = _readable(conn, "SELECT * FROM grants WHERE id=?", (grant_id,),
                        "grant")
        if not row:
            _refuse("grant", ifc.GRANT_MISSING, grant_id)
        return _verified_grant(conn, row[0], "grant")

    def grants(self, scope: str, at: Optional[str] = None) -> List[ifc.Grant]:
        if not scope:
            _refuse("grants", ifc.ARGUMENT_MISSING, "grants names its scope")
        when = _utc("grants", "at", at) or self.now()
        conn = self.connection()
        orphans = _readable(conn, "SELECT entity_id FROM events WHERE "
                                  "entity_type='grant' AND entity_id NOT IN "
                                  "(SELECT id FROM grants) AND entity_id NOT IN "
                                  "(SELECT entity_id FROM events WHERE "
                                  "entity_type='grant' AND state_to='revoked') "
                                  "GROUP BY entity_id", (), "grants")
        if orphans:
            _refuse("grants", ifc.SCHEMA_REFUSED,
                    f"the ledger holds a grant event whose row is gone (%s); an "
                    f"authority that no row can check is not no authority"
                    % [row[0] for row in orphans[:3]])
        rows = _readable(conn, "SELECT * FROM grants ORDER BY created_at, id", (),
                         "grants")
        checked = [_verified_grant(conn, row, "grants") for row in rows]
        if _restored(conn, "grants") is not None:
            # the store cannot tell whether a live grant was spent after the
            # backup, so it hands out none until the acceptance held them (R11)
            return []
        return [one for one in checked
                if one.scope == scope and one.state == "active"
                and one.consumed_at is None
                and (one.expires_at is None or one.expires_at > when)]

    def named_grants(self, scope: str) -> List[ifc.Grant]:
        """Every grant of one scope, whatever its state, each row checked.

        `grants` answers the register's **live** grants; the one question an act
        asks -- was this grant spent by THIS act? -- also needs the spent rows
        the same scope holds. A row whose ledger events do not say the same
        thing refuses, as every grant read here does.
        """
        if not scope:
            _refuse("named_grants", ifc.ARGUMENT_MISSING,
                    "named_grants names its scope")
        conn = self.connection()
        rows = _readable(conn, "SELECT * FROM grants WHERE scope=? "
                               "ORDER BY created_at, rowid", (scope,),
                         "named_grants")
        return [_verified_grant(conn, row, "named_grants") for row in rows]

    def unaccepted_restore(self):
        """The restore this store holds that no acceptance has settled, or None.

        A marker that cannot be read refuses, as every read of it does: "no
        restore" is a fact, not a default.
        """
        return _restored(self.connection(), "unaccepted_restore")

    def spent_after_restore(self, grant) -> bool:
        """Did this grant's spend come after the store's latest restore?

        A spend the store cannot place after a restore it holds may be one the
        restored history already replaced, so it carries nothing. An unspent
        grant is not this question (True); a store with no restore answers True.
        """
        conn = self.connection()
        seq, _drill, _at = _restore_seq(conn, "spent_after_restore")
        if seq is None:
            return True
        row = conn.execute(
            "SELECT MAX(seq) FROM events WHERE entity_type='grant' AND "
            "entity_id=? AND json_extract(payload, '$.action')='consume'",
            (str(getattr(grant, "grant_id", "") or ""),)).fetchone()
        if row is None or row[0] is None:
            return True
        return int(row[0]) > int(seq)

    def require_grant(self, scope: str, at: Optional[str] = None) -> ifc.Grant:
        if not scope:
            _refuse("require_grant", ifc.ARGUMENT_MISSING,
                    "a grant is required for a named scope")
        when = _utc("require_grant", "at", at) or self.now()
        conn = self.connection()
        held = _restored(conn, "require_grant")
        if held is not None:
            # no usable grant until the act; the frozen interface names
            # grant_missing here, and the text keeps the two apart
            _refuse("require_grant", ifc.GRANT_MISSING,
                    f"the store holds a restore that has not been accepted "
                    f"({held.get('drill')}): every grant it holds reads "
                    f"OUTCOME_UNKNOWN until accept_restored records the act")
        everything = _readable(conn, "SELECT * FROM grants ORDER BY created_at, "
                                     "id", (), "require_grant")
        for candidate in everything:
            _verified_grant(conn, candidate, "require_grant")
        rows = [row for row in everything if row["scope"] == scope]
        live = [_as_grant(row) for row in rows
                if row["state"] == "active" and row["consumed_at"] is None
                and (row["expires_at"] is None or row["expires_at"] > when)]
        if live:
            # a new approval for a scope used before works: live first
            live.sort(key=lambda one: (one.expires_at or "9999-12-31T23:59:59",
                                       one.source_id, one.grant_id))
            return live[0]
        if not rows:
            raise ifc.InterfaceRefused(INTERFACE, "require_grant",
                                       ifc.GRANT_MISSING, scope)
        spent = [row for row in rows if row["consumed_at"] is not None]
        if spent:
            raise ifc.InterfaceRefused(INTERFACE, "require_grant",
                                       ifc.GRANT_CONSUMED, spent[0]["id"])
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
        """A pending grant becomes active — if its source is still an owner's.

        The source, the owner channel and the pair are checked again **inside the
        transaction**, so a relayed or harness ruling recorded after the grant was
        created stops it here.
        """
        _text("activate_grant", "grant_id", grant_id, required=True)
        when = _utc("activate_grant", "at", at) or self.now()
        conn = self.connection()
        with _Unit(conn, "activate_grant"):
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant_id,)).fetchone()
            if row is None:
                _refuse("activate_grant", ifc.GRANT_MISSING, grant_id)
            if row["state"] != "pending":
                _refuse("activate_grant", ifc.ILLEGAL_TRANSITION,
                        f"{grant_id} is {row['state']}; only a pending grant "
                        f"becomes active, and a revoked or spent one has no route "
                        f"back")
            if row["expires_at"] is not None and row["expires_at"] <= when:
                _refuse("activate_grant", ifc.GRANT_EXPIRED,
                        f"{grant_id} ended at {row['expires_at']} before it could "
                        f"be activated")
            _verified_grant(conn, row, "activate_grant")
            source = canonical_source(conn, row["source_kind"],
                                      row["source_id"],
                                      manifest_id=row["manifest_id"],
                                      call="activate_grant")
            if source != row["source_id"]:
                _refuse("activate_grant", ifc.SCHEMA_REFUSED,
                        f"grant {grant_id}: the row's source is "
                        f"{row['source_id']!r}, which is not canonical "
                        f"({source!r})")
            if row["source_kind"] != "g0_manifest":
                _check_owner_channel(conn, source, "activate_grant")
            self._check_one_act(conn, row["scope"], source, "activate_grant")
            self._check_source_after_restore(conn, source, "activate_grant")
            revision = self.ledger.current_revision(conn, "grant", grant_id)
            self.ledger.append(conn, ifc.Event(
                event_id="grant:%s:active:%d" % (grant_id, revision + 1),
                kind="grant", entity_type="grant", entity_id=grant_id, at=when,
                state_from="pending", state_to="active",
                payload={"step": "activate_grant"}), revision)
            conn.execute("UPDATE grants SET state='active' WHERE id=? AND "
                         "state='pending'", (grant_id,))
            # one active grant per scope (READ7-C F1): the owner's later comment
            # replaces the source, so an earlier **live** grant on this scope is
            # spent by the new one — two live grants would let one scope be
            # answered twice, and a close would read the older source. A grant
            # an act already spent keeps that act's name: a replacement cannot
            # rewrite which act used it.
            for other in conn.execute(
                    "SELECT id FROM grants WHERE scope=? AND state='active' "
                    "AND id<>? AND consumed_at IS NULL ORDER BY rowid",
                    (row["scope"], grant_id)):
                other_id = str(other["id"])
                other_rev = self.ledger.current_revision(conn, "grant", other_id)
                self.ledger.append(conn, ifc.Event(
                    event_id="grant:%s:replaced:%d" % (other_id, other_rev + 1),
                    kind="grant", entity_type="grant", entity_id=other_id,
                    at=when, state_from="active", state_to="active",
                    payload={"step": "activate_grant", "action": "consume",
                             "action_id": "replaced:%s" % grant_id,
                             "replaced_by": grant_id}), other_rev)
                # a replaced grant is spent, not moved to a state of its own
                # (the frozen state table has none): the row keeps its state and
                # says by consumed_at which act took it
                conn.execute(
                    "UPDATE grants SET consumed_at=?, action_id=? "
                    "WHERE id=? AND state='active' AND consumed_at IS NULL",
                    (when, "replaced:%s" % grant_id, other_id))
            return _as_grant(conn.execute("SELECT * FROM grants WHERE id=?",
                                          (grant_id,)).fetchone())

    def revoke_grant(self, grant_id: str, reason: str, source_id: str,
                     at: str = "") -> ifc.Grant:
        """A revocation records why; a revoked grant stays revoked."""
        _text("revoke_grant", "grant_id", grant_id, required=True)
        _text("revoke_grant", "reason", reason, required=True)
        _text("revoke_grant", "source_id", source_id, required=True)
        when = _utc("revoke_grant", "at", at) or self.now()
        conn = self.connection()
        with _Unit(conn, "revoke_grant"):
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant_id,)).fetchone()
            if row is None:
                _refuse("revoke_grant", ifc.GRANT_MISSING, grant_id)
            _verified_grant(conn, row, "revoke_grant")
            source = canonical_source(conn, "owner_comment", source_id,
                                      call="revoke_grant")
            _check_owner_channel(conn, source, "revoke_grant")
            if row["state"] == "revoked":
                _refuse("revoke_grant", ifc.ILLEGAL_TRANSITION,
                        f"{grant_id} is already revoked")
            revision = self.ledger.current_revision(conn, "grant", grant_id)
            self.ledger.append(conn, ifc.Event(
                event_id="grant:%s:revoked:%d" % (grant_id, revision + 1),
                kind="grant", entity_type="grant", entity_id=grant_id, at=when,
                state_from=row["state"], state_to="revoked",
                payload={"reason": reason, "source": source}), revision)
            conn.execute("UPDATE grants SET state='revoked', revoked_at=? "
                         "WHERE id=? AND state<>'revoked'", (when, grant_id))
            return _as_grant(conn.execute("SELECT * FROM grants WHERE id=?",
                                          (grant_id,)).fetchone())

    def decide_grant(self, grant_id: str, state: str, actor: str,
                     reason: str, at: str = "", source: str = "",
                     asked_by: str = "") -> ifc.Grant:
        """The one act on a grant held after a restore: back to active, or revoked.

        `hold_active_grants` holds every grant a restore made untrustworthy; this
        is how a person settles one, with their own name and reason. It applies
        only to a held grant: an active or a revoked grant is not a question this
        act answers. The event carries the act's own moment (`at`), the owner
        comment it rests on (`source`) and, when an operator asked for it, the
        asker's name (`asked_by`) -- the ledger's provenance for the act (R-5).
        """
        _text("decide_grant", "grant_id", grant_id, required=True)
        _text("decide_grant", "actor", actor, required=True)
        _text("decide_grant", "reason", reason, required=True)
        if state not in ("active", "revoked"):
            raise ifc.InterfaceRefused(
                INTERFACE, "decide_grant", ifc.REQUEST_INVALID,
                f"{state!r} is not a state this act sets (active or revoked)")
        when = _utc("decide_grant", "at", at) or self.now()
        conn = self.connection()
        with _Unit(conn, "decide_grant"):
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant_id,)).fetchone()
            if row is None:
                raise ifc.InterfaceRefused(INTERFACE, "decide_grant",
                                           ifc.GRANT_MISSING, grant_id)
            row = _verified_grant(conn, row, "decide_grant")
            if row.state != "OUTCOME_UNKNOWN":
                raise ifc.InterfaceRefused(
                    INTERFACE, "decide_grant", ifc.ILLEGAL_TRANSITION,
                    f"{grant_id} is {row.state}, not held after a restore")
            payload = {"action": "decide", "actor": actor,
                       "reason": reason, "at": when}
            if source:
                payload["source"] = str(source)
            if asked_by:
                payload["asked_by"] = str(asked_by)
            revision = self.ledger.current_revision(conn, "grant", grant_id)
            self.ledger.append(conn, ifc.Event(
                event_id="grant:%s:decide:%d" % (grant_id, revision + 1),
                kind="grant", entity_type="grant", entity_id=grant_id, at=when,
                state_from="OUTCOME_UNKNOWN", state_to=state,
                payload=payload), revision)
            changed = conn.execute(
                "UPDATE grants SET state=? WHERE id=? AND "
                "state='OUTCOME_UNKNOWN'", (state, grant_id))
            if changed.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "decide_grant", ifc.GRANT_MISSING,
                    f"{grant_id} moved under the act")
            return _as_grant(conn.execute("SELECT * FROM grants WHERE id=?",
                                          (grant_id,)).fetchone())

    def expire_grants(self, now: Optional[str] = None) -> List[str]:
        """End every unconsumed grant past its expiry; a consumed one is final.

        The `consumed_at IS NULL` filter is the rule: without it the UPDATE aborts
        on the first consumed grant and every other grant stays alive.
        """
        when = _utc("expire_grants", "now", now) or self.now()
        conn = self.connection()
        ended: List[str] = []
        with _Unit(conn, "expire_grants"):
            rows = conn.execute(
                "SELECT id, state, expires_at FROM grants WHERE state IN "
                "('pending', 'active') AND consumed_at IS NULL AND "
                "expires_at IS NOT NULL AND expires_at < ? "
                "ORDER BY created_at, id", (when,)).fetchall()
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
            held = _restored(conn, "consume_grant")
            if held is not None:
                # no grant can be spent before the act; grant_missing, as the
                # frozen interface names it, with the text saying which
                _refuse("consume_grant", ifc.GRANT_MISSING,
                        f"the store holds a restore that has not been accepted "
                        f"({held.get('drill')}): no grant it holds can be spent "
                        f"until accept_restored records the act")
            row = conn.execute("SELECT * FROM grants WHERE id=?",
                               (grant_id,)).fetchone()
            if row is None:
                raise ifc.InterfaceRefused(INTERFACE, "consume_grant",
                                           ifc.GRANT_MISSING, grant_id)
            row = _verified_grant(conn, row, "consume_grant")
            when = self.now()
            if row.consumed_at is not None:
                raise ifc.InterfaceRefused(INTERFACE, "consume_grant",
                                           ifc.GRANT_CONSUMED, grant_id)
            if row.state == "expired" or (
                    row.expires_at is not None and row.expires_at <= when):
                raise ifc.InterfaceRefused(INTERFACE, "consume_grant",
                                           ifc.GRANT_EXPIRED, grant_id)
            if row.state != "active":
                raise ifc.InterfaceRefused(
                    INTERFACE, "consume_grant", ifc.GRANT_MISSING,
                    f"{grant_id} is {row.state}, not active")
            revision = self.ledger.current_revision(conn, "grant", grant_id)
            self.ledger.append(conn, ifc.Event(
                event_id=event_id, kind="grant", entity_type="grant",
                entity_id=grant_id, at=when, state_from=row.state,
                state_to=row.state,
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
        conn = self.connection()
        when = self.now()
        with _Unit(conn, "place_hold"):
            _scope("place_hold", scope)
            _refuse_scope_twin(conn, scope, "place_hold")
            source = canonical_source(conn, "owner_comment", source_id,
                                      call="place_hold")
            _check_owner_channel(conn, source, "place_hold")
            hold_id = _new_id("H")
            conn.execute(
                "INSERT INTO owner_holds(id, scope, reason, source_id, state, "
                "created_at) VALUES(?, ?, ?, ?, 'held', ?)",
                (hold_id, scope, reason, source, when))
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
                entity_type="hold", entity_id=hold_id, at=when,
                state_from=None, state_to="held",
                payload={"scope": scope, "reason": reason,
                         "source_id": source,
                         "predicates": [_predicate_facts(p) for p in checked]}),
                0)
            return self._hold(conn, hold_id, "place_hold")

    def holds(self, scope: Optional[str] = None) -> List[ifc.Hold]:
        """Every hold, verified against its events first, then the scope filter.

        A row is compared with its ledger event **before** any filter: a hold
        whose scope was changed behind the register's back is refused by name,
        never dropped out of the answer.
        """
        conn = self.connection()
        self._refuse_orphan_events(conn, "hold", "owner_holds", "id", "holds")
        rows = _readable(conn, "SELECT id FROM owner_holds ORDER BY created_at, "
                               "id", (), "holds")
        holds = [self._hold(conn, row["id"], "holds") for row in rows]
        if scope is None:
            return holds
        return [one for one in holds if one.scope == scope]

    def _refuse_orphan_events(self, conn, entity_type, table, column, call):
        """A recorded row that has gone, with no event that explains it."""
        rows = _readable(
            conn, "SELECT entity_id FROM events WHERE entity_type=? AND "
                  "entity_id NOT IN (SELECT %s FROM %s) AND entity_id NOT IN "
                  "(SELECT entity_id FROM events WHERE entity_type=? AND "
                  "state_to IN ('released', 'revoked')) GROUP BY entity_id"
                  % (column, table), (entity_type, entity_type), call)
        if rows:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"the ledger holds %d %s event(s) whose row is gone and "
                    f"which no release or revocation explains: "
                    f"{[row[0] for row in rows[:3]]}"
                    % (len(rows), entity_type))

    def _hold(self, conn, hold_id, call):
        row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                           (hold_id,)).fetchone()
        if row is None:
            _refuse(call, ifc.ARGUMENT_MISSING, f"no hold {hold_id!r}")
        predicates = tuple(
            ifc.HoldPredicate(one["predicate_type"], one["ticket_key"],
                              one["ticket_state"], one["repo"], one["pr_number"],
                              one["at_id"], one["ruling_id"], one["due_at"])
            for one in conn.execute(
                "SELECT * FROM hold_predicates WHERE hold_id=? ORDER BY seq",
                (hold_id,)).fetchall())
        hold = ifc.Hold(row["id"], row["scope"], row["reason"],
                        row["source_id"], row["state"], predicates,
                        row["released_at"], row["release_reason"])
        if call in ("holds", "evaluate_hold", "release_hold", "resolve_held_action"):
            _verified_hold(conn, row, predicates, call)
        return hold

    def evaluate_hold(self, hold_id: str, facts: Dict[str, Any]) -> ifc.Hold:
        """Every predicate met by its own typed fact; an absent fact is unmet."""
        _text("evaluate_hold", "hold_id", hold_id, required=True)
        _check_facts(facts)
        facts = facts or {}
        conn = self.connection()
        with _Unit(conn, "evaluate_hold"):
            row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                               (hold_id,)).fetchone()
            if row is None:
                _refuse("evaluate_hold", ifc.ARGUMENT_MISSING,
                        f"no hold {hold_id!r}")
            if row["state"] == "released":
                return self._hold(conn, hold_id, "evaluate_hold")
            when = _utc("evaluate_hold", "now", facts.get("now")) or self.now()
            predicates = conn.execute(
                "SELECT * FROM hold_predicates WHERE hold_id=? ORDER BY seq",
                (hold_id,)).fetchall()
            _verified_hold(conn, row, tuple(_as_predicate(one)
                                            for one in predicates),
                           "evaluate_hold")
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
                    "release_reason='every predicate met', "
                    "released_by='predicates' WHERE id=? AND state='held'",
                    (when, hold_id))
                if cursor.rowcount != 1:
                    _refuse("evaluate_hold", ifc.ILLEGAL_TRANSITION,
                            f"{hold_id} was released by another writer")
            return self._hold(conn, hold_id, "evaluate_hold")

    def release_hold(self, hold_id: str, reason: str, source_id: str) -> ifc.Hold:
        _text("release_hold", "hold_id", hold_id, required=True)
        _text("release_hold", "reason", reason, required=True)
        _text("release_hold", "source_id", source_id, required=True)
        return self._release(hold_id, reason, source_id, call="release_hold")

    def resolve_held_action(self, hold_id: str, action_is_owners: bool,
                            reason: str, source_id: str,
                            at: str = "") -> ifc.Hold:
        """The AUT-5 filter's finding, recorded once — never both ways.

        If the action is not the owner's to decide, the hold ends with that reason
        and the ledger says why. If it is the owner's, the hold stays held (the
        ask is due) and the ledger records the filter's finding; the work is not
        also released.
        """
        _text("resolve_held_action", "hold_id", hold_id, required=True)
        _text("resolve_held_action", "reason", reason, required=True)
        _text("resolve_held_action", "source_id", source_id, required=True)
        if type(action_is_owners) is not bool:
            _refuse("resolve_held_action", ifc.ARGUMENT_MISSING,
                    "action_is_owners is true or false")
        if not action_is_owners:
            return self._release(hold_id, reason, source_id,
                                 call="resolve_held_action", at=at)
        conn = self.connection()
        with _Unit(conn, "resolve_held_action"):
            row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                               (hold_id,)).fetchone()
            if row is None:
                _refuse("resolve_held_action", ifc.ARGUMENT_MISSING,
                        f"no hold {hold_id!r}")
            if row["state"] == "released":
                return self._hold(conn, hold_id, "resolve_held_action")
            source = canonical_source(conn, "owner_comment", source_id,
                                      call="resolve_held_action")
            _check_owner_channel(conn, source, "resolve_held_action")
            when = _utc("resolve_held_action", "at", at) or self.now()
            revision = self.ledger.current_revision(conn, "hold", hold_id)
            self.ledger.append(conn, ifc.Event(
                event_id="hold:%s:ask:%d" % (hold_id, revision + 1),
                kind="note", entity_type="hold", entity_id=hold_id, at=when,
                state_from="held", state_to="held",
                payload={"action_is_owners": True, "ask": "owner",
                         "reason": reason, "source": source}), revision)
            return self._hold(conn, hold_id, "resolve_held_action")

    def _release(self, hold_id, reason, source_id, call, at=""):
        conn = self.connection()
        with _Unit(conn, call):
            row = conn.execute("SELECT * FROM owner_holds WHERE id=?",
                               (hold_id,)).fetchone()
            if row is None:
                _refuse(call, ifc.ARGUMENT_MISSING, f"no hold {hold_id!r}")
            predicates = tuple(_as_predicate(one) for one in conn.execute(
                "SELECT * FROM hold_predicates WHERE hold_id=? ORDER BY seq",
                (hold_id,)).fetchall())
            _verified_hold(conn, row, predicates, call)
            if row["state"] == "released":
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"hold {hold_id} was released on {row['released_at']} "
                        f"({row['release_reason']}); a release records why once")
            # the source is checked by the same rule as an approval: a relayed
            # or harness-authored source releases nothing here
            source = canonical_source(conn, "owner_comment", source_id, call=call)
            _check_owner_channel(conn, source, call)
            when = _utc(call, "at", at) or self.now()
            revision = self.ledger.current_revision(conn, "hold", hold_id)
            self.ledger.append(conn, ifc.Event(
                event_id="hold:%s:released:%d" % (hold_id, revision + 1),
                kind="hold", entity_type="hold", entity_id=hold_id, at=when,
                state_from="held", state_to="released",
                payload={"release_reason": reason, "released_by": source,
                         "action_is_owners": False}), revision)
            cursor = conn.execute(
                "UPDATE owner_holds SET state='released', released_at=?, "
                "release_reason=?, released_by=? WHERE id=? AND state='held'",
                (when, reason, source, hold_id))
            if cursor.rowcount != 1:
                _refuse(call, ifc.ILLEGAL_TRANSITION,
                        f"{hold_id} was released by another writer")
            return self._hold(conn, hold_id, call)

    # -- definitional (AUT-7): P08's module, reached through `definitional=` --
    # `core/definitional.py` owns the registered-script run, the refusal of a
    # caller-supplied result, the name check, the condition state and the
    # verbatim rule reader; the register only hands the four frozen calls over.
    def record_definitional(self, ruling):
        return self._definitional.record_definitional(ruling)

    def record_measurement(self, measurement):
        return self._definitional.record_measurement(measurement)

    def record_condition_met(self, ruling_id, at, evidence, source="",
                             actor=""):
        return self._definitional.record_condition_met(
            ruling_id, at, evidence, source=source, actor=actor)

    def decide_definitional(self, ruling_id, candidate, source_id):
        return self._definitional.decide_definitional(ruling_id, candidate,
                                                      source_id)


# ---------------------------------------------------------------------------
# Rows, predicates, facts and the row-versus-event checks.
# ---------------------------------------------------------------------------

def _highest_seq(conn, entity_type, entity_id, call):
    if entity_id is None:
        rows = _readable(conn, "SELECT MAX(seq) FROM events WHERE entity_type=?",
                         (entity_type,), call)
    else:
        rows = _readable(conn, "SELECT MAX(seq) FROM events WHERE entity_type=? "
                               "AND entity_id=?", (entity_type, entity_id), call)
    return int(rows[0][0] or 0)


def _check_owner_channel(conn, source, call):
    """The source must not be something the store holds, and must be the owner's.

    The id of any ruling, relay, directive, grant, hold, session or measurement is
    refused; and a ruling recorded with this exact source id that is not
    owner-authored makes the source a relayed or harness word, which approves
    nothing.
    """
    for row in _readable(conn, "SELECT author_kind, source_id FROM rulings", (),
                         call):
        if row["source_id"] != source:
            continue
        if row["author_kind"] == "owner":
            return
        _refuse(call, ifc.GRANT_RELAY_ACTIVE
                if row["author_kind"] == "relay"
                else ifc.TRANSCRIPT_NOT_APPROVAL,
                f"{source!r} is {row['author_kind']}-authored; only the owner's "
                f"own comment is authority")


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


def _check_facts(facts):
    """The facts a hold is evaluated against are typed, never raw truthiness."""
    call = "evaluate_hold"
    if facts is None:
        return
    if not isinstance(facts, dict):
        _refuse(call, ifc.ARGUMENT_MISSING,
                "facts is a mapping keyed by predicate type")
    _utc(call, "now", facts.get("now"))
    unknown = sorted(set(facts) - {"ticket_status", "pr_merged", "at_green",
                                   "ruling_present", "now"})
    if unknown:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"facts {unknown} are not predicate types "
                f"(ticket_status, pr_merged, at_green, ruling_present, now)")
    for name in ("ticket_status", "pr_merged", "at_green", "ruling_present"):
        value = facts.get(name)
        if value is None:
            continue
        if not isinstance(value, dict):
            _refuse(call, ifc.ARGUMENT_MISSING,
                    f"fact {name} is a mapping, not {type(value).__name__}")
        for key, inner in value.items():
            if type(key) is not str and type(key) is not int:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"fact {name} has a {type(key).__name__} key")
            if name == "ticket_status":
                if type(inner) is not str or inner not in schema.TICKET_STATES:
                    _refuse(call, ifc.ARGUMENT_MISSING,
                            f"fact ticket_status[{key!r}] is {inner!r}, not a "
                            f"ticket state {list(schema.TICKET_STATES)}")
            elif name == "pr_merged":
                _check_merged(call, key, inner)
            elif type(inner) is not bool:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"fact {name}[{key!r}] is {inner!r}; it is True or "
                        f"False, nothing else")


def _check_merged(call, key, inner):
    if not isinstance(inner, dict):
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"fact pr_merged[{key!r}] is a mapping of number -> True/False")
    for number, value in inner.items():
        if type(number) is not int:
            _refuse(call, ifc.ARGUMENT_MISSING,
                    f"fact pr_merged[{key!r}] has a {type(number).__name__} key")
        if type(value) is not bool:
            _refuse(call, ifc.ARGUMENT_MISSING,
                    f"fact pr_merged[{key!r}][{number}] is {value!r}; it is True "
                    f"or False, nothing else")


def _fact_met(row, facts):
    """A fact the mapping does not carry is unmet, never met."""
    kind = row["predicate_type"]
    if kind == "ticket_status":
        return (facts.get("ticket_status") or {}).get(row["ticket_key"]) \
            == row["ticket_state"]
    if kind == "pr_merged":
        by_repo = (facts.get("pr_merged") or {}).get(row["repo"]) or {}
        return by_repo.get(row["pr_number"]) is True
    if kind == "at_green":
        return (facts.get("at_green") or {}).get(row["at_id"]) is True
    if kind == "ruling_present":
        return (facts.get("ruling_present") or {}).get(row["ruling_id"]) is True
    if kind == "time":
        now = facts.get("now")
        return bool(now) and now >= row["due_at"]
    return False


def _as_predicate(row):
    return ifc.HoldPredicate(row["predicate_type"], row["ticket_key"],
                             row["ticket_state"], row["repo"], row["pr_number"],
                             row["at_id"], row["ruling_id"], row["due_at"])


def _verified_conflict(conn, row, call):
    """A conflict row must be the register's: its events say the same thing.

    The ruling, both relays and the state are compared; a row marked `resolved`
    without the owner's resolution event behind it is refused, so a direct UPDATE
    cannot free the work a conflict holds.
    """
    events = conn.execute("SELECT * FROM events WHERE "
                          "entity_type='relay_conflict' AND entity_id=? "
                          "ORDER BY seq", (row["id"],)).fetchall()
    if not events:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"relay conflict {row['id']!r} has no ledger event: the row is "
                f"not the register's")
    opened = _payload(events[0])
    for name in ("ruling_claimed", "relay_a", "relay_b"):
        if opened.get(name) != row[name]:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"relay conflict {row['id']!r}: its row says "
                    f"{name}={row[name]!r}, its ledger event says "
                    f"{opened.get(name)!r}")
    for side in (row["relay_a"], row["relay_b"]):
        found = conn.execute("SELECT 1 FROM relays WHERE id=?",
                             (side,)).fetchone()
        if found is None:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"relay conflict {row['id']!r} names the relay {side!r}, "
                    f"which the store does not hold")
    resolved = [event for event in events if _payload(event).get("holds")]
    if row["state"] == "resolved":
        if not resolved:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"relay conflict {row['id']!r} is 'resolved' but its ledger "
                    f"holds no owner's resolution event")
        last = _payload(resolved[-1])
        if last.get("source") != row["resolution_source_id"]:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"relay conflict {row['id']!r}: the resolution's source is "
                    f"{row['resolution_source_id']!r}, the event says "
                    f"{last.get('source')!r}")
        if last.get("holds") not in (row["relay_a"], row["relay_b"]):
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"relay conflict {row['id']!r}: the event's holding side "
                    f"{last.get('holds')!r} is not one of the two relays")
    elif resolved:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"relay conflict {row['id']!r} is {row['state']!r} but its "
                f"ledger holds a resolution event: the row lost the outcome")
    return True


def _verified_grant(conn, row, call):
    """The row must be the register's: its events say the same thing."""
    events = conn.execute("SELECT * FROM events WHERE entity_type='grant' AND "
                          "entity_id=? ORDER BY seq", (row["id"],)).fetchall()
    if not events:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"grant {row['id']!r} has no ledger event: the row is not the "
                f"register's, and a row without its event approves nothing")
    try:
        created = json.loads(events[0]["payload"] or "{}")
    except (TypeError, ValueError):
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"grant {row['id']!r}: the creation event is not readable")
    for name in ("scope", "source_id", "expires_at"):
        if created.get(name) != row[name]:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"grant {row['id']!r}: its row says {name}={row[name]!r}, its "
                    f"ledger event says {created.get(name)!r}")
    states = [event for event in events if event["state_to"]]
    if states and states[-1]["state_to"] != row["state"]:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"grant {row['id']!r}: its row is {row['state']!r}, its last "
                f"ledger event says {states[-1]['state_to']!r}")
    consumes = [event for event in events
                if _payload(event).get("action") == "consume"]
    if (row["consumed_at"] is not None) != bool(consumes):
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"grant {row['id']!r}: consumed_at={row['consumed_at']!r} but the "
                f"ledger holds {len(consumes)} consume event(s)")
    return _as_grant(row)


def _verified_hold(conn, row, predicates, call):
    """The hold row and its predicates must be the register's own."""
    events = conn.execute("SELECT * FROM events WHERE entity_type='hold' AND "
                          "entity_id=? ORDER BY seq", (row["id"],)).fetchall()
    if not events:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"hold {row['id']!r} has no ledger event: the row is not the "
                f"register's")
    created = _payload(events[0])
    for name in ("scope", "reason", "source_id"):
        if created.get(name) != row[name]:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"hold {row['id']!r}: its row says {name}={row[name]!r}, its "
                    f"ledger event says {created.get(name)!r}")
    placed = [_predicate_facts(one) for one in predicates]
    if created.get("predicates") != placed:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"hold {row['id']!r}: its predicates are {placed}, its ledger "
                f"event says {created.get('predicates')!r}")
    states = [event for event in events if event["state_to"]]
    if states and states[-1]["state_to"] != row["state"]:
        _refuse(call, ifc.SCHEMA_REFUSED,
                f"hold {row['id']!r}: its row is {row['state']!r}, its last "
                f"ledger event says {states[-1]['state_to']!r}")
    if row["state"] == "released":
        last = _payload(states[-1]) if states else {}
        if last.get("release_reason") != row["release_reason"]:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"hold {row['id']!r}: its row was released for "
                    f"{row['release_reason']!r}, its ledger event says "
                    f"{last.get('release_reason')!r}")
    return True


def _predicate_facts(predicate):
    """Every field of a predicate, so the event can prove the row."""
    return {"predicate_type": predicate.predicate_type,
            "ticket_key": predicate.ticket_key,
            "ticket_state": predicate.ticket_state,
            "repo": predicate.repo,
            "pr_number": predicate.pr_number,
            "at_id": predicate.at_id,
            "ruling_id": predicate.ruling_id,
            "due_at": predicate.due_at}


def _payload(row):
    try:
        return json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return {}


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
