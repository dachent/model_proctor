#!/usr/bin/env python3
"""assignment — PLN-4: one keyed field write over a version, and one use.

An assignment is the governor's statement that *this* run may work *this*
ticket against *this* plan: `arguspilot.assignment/v1` over the ticket, the plan
locator and digest, a request id, a nonce, a run id, a lane and its times,
signed. It is written to the ticket as **one field**, and the text in that field
carries everything needed to verify it — body, request id, nonce, run id, plan
digest and locator, ticket, lane, issued, expires and the signature — so a
verifier needs the text, the key and what it expects, nothing else.

Four properties, each with the scene that shows it:

  * **Minted only over a binding that was read back.** `mint()` takes the plan
    binding `plan_publish.dispatchable()` returns (digest *and* locator, both
    read from the plan home now) and refuses `policy_refused` when either is
    missing: a ledger row is not a binding.
  * **Written over the version just read** (the lead's field-write ruling).
    `write()` reads the field, writes over that version with the writer's one
    intent (`RemoteWriter.send`, kind `field_write`), and reads it back: the
    state is `confirmed` only if the text read is the text sent. Another value
    standing there afterwards is `landed and overwritten` — a settled end that is
    never sent again and never dispatched, because the assignment is not ours.
  * **Verified from the field, now.** `verify()` reads the field, parses the
    text, checks the signature, and compares the ticket, the lane, the run, the
    plan's locator *and* digest, and the times (`issued <= now < expires`, and a
    clock before the ticket's newest ledger event is refused). Nothing about it
    is optional; another person's text or an older assignment is refused with its
    name.
  * **Used once, ever.** `use()` writes the `assignment used` event whose id
    comes from the nonce alone, in the caller's unit — the one that starts the
    run — so a second use is refused whatever project, run or request it names.

Refusal codes are the interface's own (R-S2-3): `policy_refused` for a mint with
no binding, `grant_missing` for a forged, foreign, absent or overwritten
assignment, `grant_expired` for one past its expiry, `version_conflict` for a
moved plan or an overwritten field, `schema_refused` for a clock that went back
or a field without a version, `adapter_unknown` for a write that is not settled,
`duplicate_event` for a second use.

The signing key is an argument for the call, from `kvget` at run time; this
module reads, stores and logs none.

Stdlib only, Python 3.10.

CLI (the control: mint, write, verify, and a second use against one adapter):
  python core/assignment.py --probe <ticket> --tracker <file.py:Class> \
      --lane <lane> --key <key>
"""
import argparse
import datetime
import hashlib
import hmac
import importlib.util
import json
import os
import secrets
import sys
import time
from dataclasses import dataclass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402

INTERFACE = "Assignment"
SCHEMA = "arguspilot.assignment/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-pln-4-assignment",)

# LED-4's kind for one tracker field write (lead ruling 2026-12-24).
FIELD_WRITE = "field_write"

# The name of the settled end in which another value stands where ours was.
OVERWRITTEN = "landed and overwritten"

# The field the assignment is written to by default; a tracker names its own.
FIELD = "assignment"
DEFAULT_TTL_S = 900
MAX_TTL_S = 7 * 24 * 3600

# The event that spends an assignment, and the entity it is recorded on.
USE_EVENT = "assignment used"
USE_ENTITY = "assignment_use"

# The event that records a mint, and the constant for "this ticket has no event".
MINT_EVENT = "assignment minted"
MINT_ENTITY = "assignment_mint"
NO_EVENT = "no-ledger-event"

# The field's text is one compact JSON record; anything of this size is not one.
TEXT_LIMIT = 16 * 1024
HEX = set("0123456789abcdef")


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def format_time(moment):
    """Seconds since the epoch -> the ledger's UTC format, second resolution."""
    return datetime.datetime.fromtimestamp(
        float(moment), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def parse_time(text):
    """The same format -> seconds since the epoch. A bad text is a refusal."""
    if not isinstance(text, str) or not text.strip():
        _refuse("parse_time", ifc.ARGUMENT_MISSING, "a timestamp is text")
    try:
        moment = datetime.datetime.strptime(text.strip(), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        _refuse("parse_time", ifc.SCHEMA_REFUSED,
                "%r is not %s" % (text, "YYYY-MM-DDTHH:MM:SS"))
    return moment.replace(tzinfo=datetime.timezone.utc).timestamp()


def _canonical(body):
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def _text(call, name, value):
    if not isinstance(value, str) or not value.strip():
        _refuse(call, ifc.ARGUMENT_MISSING, "%s is a non-empty string" % name)
    return value


def _whole(call, name, value, low, high):
    if isinstance(value, bool) or not isinstance(value, int) \
            or value < low or value > high:
        _refuse(call, ifc.ARGUMENT_MISSING,
                "%s is a whole number from %d to %d" % (name, low, high))
    return value


def _finite(call, name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _refuse(call, ifc.ARGUMENT_MISSING,
                "%s is a finite number of seconds" % name)
    moment = float(value)
    if moment != moment or moment in (float("inf"), float("-inf")):
        _refuse(call, ifc.ARGUMENT_MISSING,
                "%s is a finite number of seconds" % name)
    return moment


def _hex64(value, call, name):
    """A 64-digit lower-case hex digest, before anything compares it (D6)."""
    if not isinstance(value, str) or len(value) != 64 \
            or any(character not in HEX for character in value):
        _refuse(call, ifc.GRANT_MISSING,
                "%s is not a 64-digit lower-case hex digest: not a signature "
                "this governor wrote" % name)
    return value


def _sign(key, body):
    return hmac.new(key.encode("utf-8"), _canonical(body).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def identity(ticket_key, locator, digest, nonce):
    """The assignment's id: one per (ticket, locator, digest, nonce)."""
    seed = "\n".join((ticket_key, locator, digest, nonce))
    return "asg-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class Expected:
    """What a verification is against — every field required, none optional.

    `not_before` is `newest_event_at(store, ticket)` and `minted_nonce` is
    `newest_nonce(store, ticket, lane)`: both are named by the caller, both are
    required, and `NO_EVENT` is the one value for "there is none yet". A clock
    before `not_before` went back and is refused; a nonce that is not the newest
    minted one is an older assignment and is refused (D5, D8).
    """
    ticket_key: str
    lane: str
    run_id: str
    plan_locator: str
    plan_digest: str
    now: float
    not_before: str
    minted_nonce: str


@dataclass(frozen=True)
class Assignment:
    """One `arguspilot.assignment/v1`."""
    assignment_id: str
    request_id: str
    ticket_key: str
    lane: str
    run_id: str
    locator: str
    digest: str
    nonce: str
    issued_at: str
    expires_at: str
    signature: str
    intent_key: str
    schema: str = SCHEMA

    def body(self):
        """The signed part: every field but the signature."""
        return {"schema": self.schema, "assignment_id": self.assignment_id,
                "request_id": self.request_id, "ticket_key": self.ticket_key,
                "lane": self.lane, "run_id": self.run_id,
                "locator": self.locator, "digest": self.digest,
                "nonce": self.nonce, "issued_at": self.issued_at,
                "expires_at": self.expires_at, "intent_key": self.intent_key}

    def text(self):
        """The field's value: one canonical JSON text carrying the signature."""
        body = self.body()
        body["signature"] = self.signature
        return _canonical(body)


@dataclass(frozen=True)
class Written:
    """The result of one field write: confirmed, and under which intent."""
    state: str                       # confirmed
    assignment_id: str
    intent_key: str
    remote_id: str = ""
    read_back: str = ""
    detail: str = ""


# The marks a real verification carries, and nothing else does (D3): the object
# is made here, in `verify()`, and only its presence in this set is believed --
# never a class name any caller can write.
_MARKS = set()


class _Mark(object):
    """One verification's mark: an object nobody outside this module holds."""


@dataclass(frozen=True)
class Verified:
    """An assignment that verified against what was expected of it."""
    assignment_id: str
    ticket_key: str
    lane: str
    run_id: str
    locator: str
    digest: str
    nonce: str
    intent_key: str
    version: str
    issued_at: str
    expires_at: str
    text: str
    mark: object = None


def mint(store, binding, *, ticket_key, lane, run_id, request_id, nonce, key,
         ttl_s=DEFAULT_TTL_S, clock=None):
    """Sign one assignment over a plan binding that was read back.

    `binding` is what `plan_publish.dispatchable()` answers: a digest and a
    locator, both read from the plan home now. Either missing is
    `policy_refused` — a ledger row is not a binding (PLN-3).
    """
    if binding is None or not hasattr(binding, "digest") \
            or not hasattr(binding, "locator"):
        _refuse("mint", ifc.ARGUMENT_MISSING,
                "the plan binding plan_publish.dispatchable() answers is "
                "required: its digest and its locator")
    _text("mint", "binding.locator", getattr(binding, "locator", None))
    _text("mint", "binding.digest", getattr(binding, "digest", None))
    _text("mint", "ticket_key", ticket_key)
    _text("mint", "lane", lane)
    _text("mint", "run_id", run_id)
    _text("mint", "request_id", request_id)
    _text("mint", "nonce", nonce)
    _text("mint", "key", key)
    _whole("mint", "ttl_s", ttl_s, 1, MAX_TTL_S)
    now = _finite("mint", "clock", clock() if callable(clock) else time.time())
    assignment_id = identity(ticket_key, binding.locator, binding.digest, nonce)
    issued, expires = format_time(now), format_time(now + ttl_s)
    body = {"schema": SCHEMA, "assignment_id": assignment_id,
            "request_id": request_id, "ticket_key": ticket_key, "lane": lane,
            "run_id": run_id, "locator": binding.locator,
            "digest": binding.digest, "nonce": nonce, "issued_at": issued,
            "expires_at": expires, "intent_key": "bvh:" + assignment_id}
    one = Assignment(signature=_sign(key, body), assignment_id=assignment_id,
                     request_id=request_id, ticket_key=ticket_key, lane=lane,
                     run_id=run_id, locator=binding.locator,
                     digest=binding.digest, nonce=nonce, issued_at=issued,
                     expires_at=expires, intent_key=body["intent_key"])
    if store is not None:
        _minted(store, one, at=issued)
    return one


def _minted(store, one, *, at):
    """The mint is a ledger event, so the newest nonce is a fact (D8)."""
    event_id = "assignment-minted-" + hashlib.sha256(
        one.nonce.encode("utf-8")).hexdigest()[:24]
    payload = {"schema": SCHEMA, "ticket_key": one.ticket_key, "lane": one.lane,
               "run_id": one.run_id, "nonce": one.nonce,
               "assignment_id": one.assignment_id, "locator": one.locator,
               "digest": one.digest, "cause": MINT_EVENT}
    conn = store.connection()
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id=event_id, kind="decision", entity_type=MINT_ENTITY,
            entity_id=one.assignment_id, at=at, actor="governor",
            actor_role="governor", ticket_key=one.ticket_key,
            run_id=one.run_id, evidence_hash=one.digest, payload=payload),
            store.current_revision(conn, MINT_ENTITY, one.assignment_id))
    return event_id


def newest_event_at(store, ticket_key):
    """The ticket's newest ledger event, in the ledger's own spelling (D5).

    `NO_EVENT` is the one named value for "this ticket has no event", so a caller
    never invents a timestamp for it.
    """
    _text("newest_event_at", "ticket_key", ticket_key)
    newest = ""
    for entity_type in ("ticket", "run", "assignment", "assignment_use",
                        "assignment_mint"):
        try:
            rows = store.events(entity_type, ticket_key)
        except ifc.InterfaceRefused:
            raise
        except Exception as exc:                      # noqa: BLE001
            _refuse("newest_event_at", ifc.SCHEMA_REFUSED,
                    "the ledger cannot answer for %s (%s)"
                    % (ticket_key, type(exc).__name__))
        for row in rows:
            if row.ticket_key != ticket_key and entity_type != "ticket":
                continue
            if row.at and row.at > newest:
                newest = row.at
    if not newest:
        return NO_EVENT
    return newest


def newest_nonce(store, ticket_key, lane):
    """The newest minted nonce for this ticket and lane, or NO_EVENT (D8)."""
    _text("newest_nonce", "ticket_key", ticket_key)
    _text("newest_nonce", "lane", lane)
    entity = _newest_entity(store, ticket_key, lane)
    if not entity:
        return NO_EVENT
    try:
        rows = store.events(MINT_ENTITY, entity)
    except ifc.InterfaceRefused:
        raise
    except Exception as exc:                          # noqa: BLE001
        _refuse("newest_nonce", ifc.SCHEMA_REFUSED,
                "the ledger cannot answer for %s (%s)"
                % (ticket_key, type(exc).__name__))
    if not rows:
        return NO_EVENT
    last = rows[-1]
    payload = last.payload or {}
    if payload.get("ticket_key") != ticket_key or payload.get("lane") != lane:
        return NO_EVENT
    return str(payload.get("nonce") or NO_EVENT)


def _newest_entity(store, ticket_key, lane):
    """The assignment id whose mint is the newest for this ticket and lane."""
    newest, found = "", ""
    for entity_id in _mint_entities(store, ticket_key, lane):
        rows = store.events(MINT_ENTITY, entity_id)
        for row in rows:
            payload = row.payload or {}
            if payload.get("ticket_key") != ticket_key \
                    or payload.get("lane") != lane:
                continue
            if row.at and row.at >= newest:
                newest, found = row.at, entity_id
    return found


def _mint_entities(store, ticket_key, lane):
    conn = store.connection()
    try:
        rows = conn.execute(
            "SELECT DISTINCT entity_id FROM events WHERE entity_type=?",
            (MINT_ENTITY,)).fetchall()
    except Exception as exc:                          # noqa: BLE001
        _refuse("newest_nonce", ifc.SCHEMA_REFUSED,
                "the ledger cannot answer for %s (%s)"
                % (ticket_key, type(exc).__name__))
    return [row[0] for row in rows]


def parse(text, key):
    """An assignment's text back into the record it was, or a refusal.

    The signature is checked here, so a text somebody else wrote, or one whose
    body was edited, never becomes an Assignment.
    """
    _text("parse", "text", text)
    _text("parse", "key", key)
    if len(text) > TEXT_LIMIT:
        _refuse("parse", ifc.GRANT_MISSING,
                "the field holds %d characters: not one assignment (the limit "
                "is %d)" % (len(text), TEXT_LIMIT))
    try:
        body = json.loads(text)
    except ValueError:
        _refuse("parse", ifc.GRANT_MISSING,
                "the field does not hold an assignment: not JSON")
    except RecursionError:
        _refuse("parse", ifc.GRANT_MISSING,
                "the field nests too deeply to read: not an assignment")
    if not isinstance(body, dict) or body.get("schema") != SCHEMA:
        _refuse("parse", ifc.GRANT_MISSING,
                "the field does not hold an %s" % SCHEMA)
    signature = body.pop("signature", None)
    if not isinstance(signature, str) or not signature:
        _refuse("parse", ifc.GRANT_MISSING,
                "the text in the field carries no signature: not an assignment "
                "this governor minted")
    _hex64(signature, "parse", "the field's signature")
    fields = {}
    for name in ("assignment_id", "request_id", "ticket_key", "lane", "run_id",
                 "locator", "digest", "nonce", "issued_at", "expires_at",
                 "intent_key"):
        value = body.get(name)
        if not isinstance(value, str) or not value.strip():
            _refuse("parse", ifc.GRANT_MISSING,
                    "the text in the field has no %s: not an assignment" % name)
        fields[name] = value
    if body.get("schema") != SCHEMA or set(body) != set(fields) | {"schema"}:
        _refuse("parse", ifc.GRANT_MISSING,
                "the text in the field carries fields no assignment has")
    if not hmac.compare_digest(_sign(key, body), signature):
        _refuse("parse", ifc.GRANT_MISSING,
                "%s does not carry this governor's signature: a forged or "
                "edited assignment" % fields["assignment_id"])
    return Assignment(signature=signature, schema=SCHEMA, **fields)


def _check(one, call):
    if not isinstance(one, Assignment):
        _refuse(call, ifc.ARGUMENT_MISSING,
                "an Assignment is required, not %s" % type(one).__name__)
    for name in ("assignment_id", "request_id", "ticket_key", "lane", "run_id",
                 "locator", "digest", "nonce", "issued_at", "expires_at",
                 "signature", "intent_key"):
        _text(call, name, getattr(one, name))
    return one


def _adapter(adapter, call, names):
    """A tracker the caller holds: every call this path makes must be there."""
    for name in names:
        if not callable(getattr(adapter, name, None)):
            _refuse(call, ifc.ARGUMENT_MISSING,
                    "the adapter has no %s: pass the tracker this call needs, "
                    "not %r" % (name, type(adapter).__name__))
    return adapter


def read_field(adapter, ticket_key, field):
    """The field as it stands: a `FieldView` (value and version), or None.

    Only "there is no such field" is None. A tracker that cannot read the field
    refuses here: writing over a version nobody read is the lost update the base
    version exists to stop.
    """
    _text("read_field", "ticket_key", ticket_key)
    _adapter(adapter, "read_field", ("read_field",))
    try:
        return adapter.read_field(ticket_key, field)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.KEY_LOOKUP_MISSING:
            return None
        raise


def write(writer, adapter, one, *, field=FIELD, run_id=None, now=None):
    """One keyed field write over the version just read, through the writer.

    The order the ruling asks for: **read** the field (its version is the base),
    **write over that version** with the `RemoteWriter`'s one intent (another
    version is `VERSION_CONFLICT`, nothing written), then **read it back** — the
    state is `confirmed` only when the text read is the text sent, and another
    value there is `landed and overwritten`, refused with its name and never sent
    again. An expired assignment is refused before anything is sent.

    `writer` is the `RemoteWriter` the governor holds and `adapter` its gated
    tracker; this module keeps no settling of its own, so a write that is not
    `CONFIRMED` refuses `adapter_unknown` naming the intent.
    """
    _check(one, "write")
    _adapter(writer, "write", ("send",))
    _adapter(adapter, "write", ("set_field", "read_field"))
    _text("write", "field", field)
    moment = _finite("write", "now", now if now is not None else time.time())
    if moment >= parse_time(one.expires_at):
        _refuse("write", ifc.GRANT_EXPIRED,
                "%s expired at %s" % (one.assignment_id, one.expires_at))
    value = one.text()
    base = read_field(adapter, one.ticket_key, field)
    # the base version is what was just read; a field the tracker says it does
    # not hold is written over the empty version, "it must not exist"
    expected = "" if base is None else getattr(base, "version", "")
    if not isinstance(expected, str) or (base is not None and not expected):
        _refuse("write", ifc.SCHEMA_REFUSED,
                "the field on %s read back without a version token: there is "
                "nothing to write over" % one.ticket_key)

    # the same key again stands on the version its first attempt read: a write is
    # never re-based by reading again (the writer refuses that by name)
    stored = writer.intent_by_key(one.intent_key)
    if stored is not None and stored.expected_version is not None:
        expected = stored.expected_version

    def call(watched, key):
        return watched.set_field(one.ticket_key, field, value, expected, key)

    outcome = writer.send(adapter, call, kind=FIELD_WRITE,
                          target=one.ticket_key, body=value,
                          key=one.intent_key, ticket_key=one.ticket_key,
                          run_id=run_id or one.run_id,
                          expected_version=expected)
    intent = getattr(outcome, "intent", None)
    state = str(getattr(intent, "state", "") or "")
    why = str(getattr(outcome, "why", "") or "")
    if state != "CONFIRMED" or OVERWRITTEN in why:
        if OVERWRITTEN in why:
            _refuse("write", ifc.VERSION_CONFLICT,
                    "%s: another value stands in the field on %s, so the "
                    "assignment is not ours (intent %s); it is never sent again"
                    % (OVERWRITTEN, one.ticket_key,
                       getattr(intent, "intent_id", "")))
        _refuse("write", ifc.ADAPTER_UNKNOWN,
                "%s is not settled: intent %s is %s (%s); a write in doubt is "
                "never repeated and never dispatched"
                % (one.assignment_id, getattr(intent, "intent_id", ""),
                   state or "unrecorded", why))
    after = read_field(adapter, one.ticket_key, field)
    value_now = None if after is None else getattr(after, "value", None)
    if value_now != value:
        _refuse("write", ifc.VERSION_CONFLICT,
                "%s: the field on %s holds %r, not the assignment that was "
                "written; that assignment is not ours (intent %s)"
                % (OVERWRITTEN, one.ticket_key, value_now,
                   getattr(intent, "intent_id", "")))
    return Written("confirmed", one.assignment_id, one.intent_key,
                   remote_id=(getattr(getattr(outcome, "result", None),
                                      "remote_id", "") or ""),
                   read_back=value)


def _check_expected(expected):
    if not isinstance(expected, Expected):
        _refuse("verify", ifc.ARGUMENT_MISSING,
                "an Expected is required: the ticket, lane, run, plan binding "
                "and the clock, none optional")
    for name in ("ticket_key", "lane", "run_id", "plan_locator", "plan_digest"):
        _text("verify", name, getattr(expected, name))
    _finite("verify", "now", expected.now)
    for name in ("not_before", "minted_nonce"):
        _text("verify", name, getattr(expected, name))
    return expected


def verify(adapter, expected, *, key, field=FIELD):
    """Verify the assignment the field holds **now** against what is expected.

    Reads the field, parses the text, checks the signature, then the ticket, the
    lane, the run, the plan's locator and digest, and the times. Another person's
    text, an older assignment and an expired one are refused with their name.
    """
    _check_expected(expected)
    _text("verify", "key", key)
    _text("verify", "field", field)
    current = read_field(adapter, expected.ticket_key, field)
    if current is None:
        _refuse("verify", ifc.GRANT_MISSING,
                "the field on %s holds nothing: no assignment is on this ticket"
                % expected.ticket_key)
    text = getattr(current, "value", None)
    if not isinstance(text, str) or not text.strip():
        _refuse("verify", ifc.GRANT_MISSING,
                "the field on %s holds nothing: an empty value is not an "
                "assignment" % expected.ticket_key)
    one = parse(text, key)
    for name, want in (("ticket_key", expected.ticket_key),
                       ("lane", expected.lane), ("run_id", expected.run_id)):
        if getattr(one, name) != want:
            _refuse("verify", ifc.GRANT_MISSING,
                    "%s was minted for %s %r, not %r"
                    % (one.assignment_id, name, getattr(one, name), want))
    if one.locator != expected.plan_locator:
        _refuse("verify", ifc.VERSION_CONFLICT,
                "%s binds plan locator %r, not the current plan locator %r"
                % (one.assignment_id, one.locator, expected.plan_locator))
    if one.digest != expected.plan_digest:
        _refuse("verify", ifc.VERSION_CONFLICT,
                "%s binds plan digest %r, not the current plan digest %r"
                % (one.assignment_id, one.digest, expected.plan_digest))
    if expected.minted_nonce != NO_EVENT and one.nonce != expected.minted_nonce:
        _refuse("verify", ifc.GRANT_MISSING,
                "%s carries nonce %r, and the newest minted for %s on %s is %r: "
                "it is an older assignment"
                % (one.assignment_id, one.nonce, expected.ticket_key,
                   expected.lane, expected.minted_nonce))
    moment = _finite("verify", "now", expected.now)
    issued, expires = parse_time(one.issued_at), parse_time(one.expires_at)
    if moment < issued:
        _refuse("verify", ifc.SCHEMA_REFUSED,
                "%s was issued at %s, after the clock says it is (%s): a clock "
                "that went back revives nothing"
                % (one.assignment_id, one.issued_at, format_time(moment)))
    if moment >= expires:
        _refuse("verify", ifc.GRANT_EXPIRED,
                "%s expired at %s" % (one.assignment_id, one.expires_at))
    if expected.not_before != NO_EVENT \
            and moment < parse_time(expected.not_before):
        _refuse("verify", ifc.SCHEMA_REFUSED,
                "the clock (%s) is before the ticket's newest ledger event "
                "(%s): it went back" % (format_time(moment),
                                        expected.not_before))
    mark = _Mark()
    _MARKS.add(id(mark))
    return Verified(one.assignment_id, one.ticket_key, one.lane, one.run_id,
                    one.locator, one.digest, one.nonce, one.intent_key,
                    getattr(current, "version", "") or "", one.issued_at,
                    one.expires_at, text, mark)


def _fields_of(text):
    """The fields a signed text carries, shape-checked, without the key (E2).

    `use()` holds a `Verified`, whose mark says `verify()` checked the signature
    already; what it must not do is believe the object's own fields, which
    `dataclasses.replace()` can move while the text stays the signed one.
    """
    _text("use", "text", text)
    if len(text) > TEXT_LIMIT:
        _refuse("use", ifc.GRANT_MISSING,
                "the Verified's text is over %d characters: not an assignment"
                % TEXT_LIMIT)
    try:
        body = json.loads(text)
    except ValueError:
        _refuse("use", ifc.GRANT_MISSING,
                "the Verified's text is not an assignment: not JSON")
    except RecursionError:
        _refuse("use", ifc.GRANT_MISSING,
                "the Verified's text nests too deeply to read")
    if not isinstance(body, dict) or not isinstance(body.get("signature"), str):
        _refuse("use", ifc.GRANT_MISSING,
                "the Verified's text carries no signature: not an assignment")
    for name in ("assignment_id", "ticket_key", "lane", "run_id", "locator",
                 "digest", "nonce", "issued_at", "expires_at"):
        if not isinstance(body.get(name), str) or not body[name].strip():
            _refuse("use", ifc.GRANT_MISSING,
                    "the Verified's text has no %s: not an assignment" % name)
    return body


def use(ledger, conn, verified, *, project_id, run_id, ticket_key, lane, at,
        now=None):
    """Spend one **verified** assignment, in the unit that starts the run (D3).

    Only what `verify()` made is accepted: its mark is one object this module
    holds and no caller can write, so a Verified built by hand, or by another
    process, is refused. The ticket, the run and the lane must be the ones being
    started, and the expiry is checked again here — a run that started late does
    not use an assignment that has since expired.
    """
    if not isinstance(verified, Verified) or verified.mark is None \
            or id(verified.mark) not in _MARKS:
        _refuse("use", ifc.GRANT_MISSING,
                "a Verified from verify() is required: an assignment that was "
                "never verified cannot be used")
    _text("use", "project_id", project_id)
    _text("use", "run_id", run_id)
    _text("use", "ticket_key", ticket_key)
    _text("use", "lane", lane)
    _text("use", "at", at)
    # what is compared is the SIGNED text, never the object's fields: a
    # dataclasses.replace() carries the mark along with it (E2)
    signed = _fields_of(verified.text)
    for name, want in (("ticket_key", ticket_key), ("run_id", run_id),
                       ("lane", lane)):
        if signed.get(name) != want:
            _refuse("use", ifc.GRANT_MISSING,
                    "%s was signed for %s %r, not %r: that is another start"
                    % (verified.assignment_id, name, signed.get(name), want))
    if signed.get("assignment_id") != verified.assignment_id:
        _refuse("use", ifc.GRANT_MISSING,
                "the Verified names %s and its text says %r: the two are not "
                "one assignment" % (verified.assignment_id,
                                    signed.get("assignment_id")))
    if signed.get("expires_at") != verified.expires_at:
        _refuse("use", ifc.GRANT_MISSING,
                "the Verified's expiry is not the signed one for %s"
                % verified.assignment_id)
    moment = _finite("use", "now", now if now is not None else time.time())
    if moment >= parse_time(signed["expires_at"]):
        _refuse("use", ifc.GRANT_EXPIRED,
                "%s expired at %s before the run started"
                % (verified.assignment_id, signed["expires_at"]))
    one = Assignment(assignment_id=verified.assignment_id, request_id="",
                     ticket_key=verified.ticket_key, lane=verified.lane,
                     run_id=verified.run_id, locator=verified.locator,
                     digest=verified.digest, nonce=verified.nonce,
                     issued_at=verified.issued_at, expires_at=verified.expires_at,
                     signature="", intent_key=verified.intent_key)
    event_id = "assignment-used-" + hashlib.sha256(
        one.nonce.encode("utf-8")).hexdigest()[:24]
    entity = one.assignment_id
    payload = {"schema": SCHEMA, "project_id": project_id, "run_id": run_id,
               "assignment_id": one.assignment_id, "nonce": one.nonce,
               "ticket_key": one.ticket_key, "locator": one.locator,
               "digest": one.digest, "cause": USE_EVENT}
    event = ifc.Event(event_id=event_id, kind="decision",
                      entity_type=USE_ENTITY, entity_id=entity, at=at,
                      actor="governor", actor_role="governor",
                      ticket_key=one.ticket_key, run_id=run_id,
                      evidence_hash=one.digest, payload=payload)
    try:
        ledger.append(conn, event,
                      ledger.current_revision(conn, USE_ENTITY, entity))
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.DUPLICATE_EVENT:
            _refuse("use", ifc.DUPLICATE_EVENT,
                    "%s is already used (%s): an assignment is spent once, "
                    "whatever project, run or request asks again"
                    % (one.assignment_id, event_id))
        raise
    row = dict(payload)
    row["event_id"] = event_id
    return row


# -- the control: mint, write, verify, and a second use -----------------------

def _load(spec):
    """`file.py:Class` -> an instance, the way core/conformance.py reads one."""
    path, _, name = (spec or "").rpartition(":")
    if not path or not name:
        _refuse("probe", ifc.ARGUMENT_MISSING,
                "--tracker wants <file.py:Class>, got %r" % (spec,))
    if not os.path.isfile(path):
        _refuse("probe", ifc.ADAPTER_UNKNOWN, "no such file: %s" % path)
    module_name = "assignment_probe_" + hashlib.sha256(
        path.encode("utf-8")).hexdigest()[:12]
    loader = importlib.util.spec_from_file_location(module_name, path)
    if loader is None or loader.loader is None:
        _refuse("probe", ifc.ADAPTER_UNKNOWN, "not a python file: %s" % path)
    module = importlib.util.module_from_spec(loader)
    try:
        loader.loader.exec_module(module)
    except Exception as exc:                      # noqa: BLE001 - any import
        _refuse("probe", ifc.ADAPTER_REFUSED,
                "%s does not import: %s: %s" % (path, type(exc).__name__, exc))
    factory = getattr(module, name, None)
    if factory is None:
        _refuse("probe", ifc.ARGUMENT_MISSING, "%s has no %s" % (path, name))
    try:
        return factory()
    except Exception as exc:                      # noqa: BLE001
        _refuse("probe", ifc.ADAPTER_REFUSED,
                "%s() failed: %s: %s" % (name, type(exc).__name__, exc))


class _Binding(object):
    """What `plan_publish.dispatchable()` answers, for the probe's own plan."""
    locator = "comment:probe"
    digest = "0" * 64


def probe(adapter, ticket_key, *, lane, field=FIELD, store=None):
    """Mint, write, verify, then use twice — one adapter, one assignment.

    The rule under test: a written assignment verifies from the field, and a
    second use of it is refused. `store` is a control.db path; without one the
    probe keeps its use event in memory, so the CLI can show the rule where no
    ledger is available.
    """
    _text("probe", "ticket_key", ticket_key)
    _text("probe", "lane", lane)
    _text("probe", "field", field)
    # the control makes its own key: no secret ever reaches an argument (D7)
    key = secrets.token_hex(32)
    now = time.time()
    one = mint(None, _Binding(), ticket_key=ticket_key, lane=lane,
               run_id="run-probe", request_id="req-probe",
               nonce="nonce-probe", key=key, ttl_s=600, clock=lambda: now)
    text = one.text()
    base = read_field(adapter, ticket_key, field)
    expected = "" if base is None else getattr(base, "version", "")
    adapter.set_field(ticket_key, field, text, expected, one.intent_key)
    written = adapter.read_field(ticket_key, field)
    if getattr(written, "value", None) != text:
        _refuse("probe", ifc.VERSION_CONFLICT,
                "%s: the field does not hold what was written" % OVERWRITTEN)
    checked = verify(adapter, Expected(ticket_key=ticket_key, lane=lane,
                                       run_id="run-probe",
                                       plan_locator=_Binding.locator,
                                       plan_digest=_Binding.digest, now=now,
                                       not_before=NO_EVENT,
                                       minted_nonce="nonce-probe"),
                     key=key, field=field)
    used = _MemoryLedger()
    first = use(used, used.connection(), checked, project_id="proj-probe",
                run_id="run-probe", ticket_key=ticket_key, lane=lane,
                at=format_time(now), now=now)
    try:
        use(used, used.connection(), checked, project_id="proj-other",
            run_id="run-probe", ticket_key=ticket_key, lane=lane,
            at=format_time(now), now=now)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            _refuse("probe", exc.code, exc.detail)
    else:
        _refuse("probe", ifc.POLICY_REFUSED,
                "a second use of %s was accepted" % one.assignment_id)
    return {"schema": SCHEMA, "ticket_key": ticket_key,
            "assignment_id": one.assignment_id, "intent_key": one.intent_key,
            "version": getattr(written, "version", None),
            "use_event": first["event_id"], "second_use": ifc.DUPLICATE_EVENT}


class _MemoryLedger(object):
    """The smallest ledger the probe needs: one event per id, refused twice."""

    def __init__(self):
        self.events_by_id = {}

    def connection(self):
        return self

    def current_revision(self, conn, entity_type, entity_id):
        return 0

    def append(self, conn, event, expected_revision):
        if event.event_id in self.events_by_id:
            raise ifc.InterfaceRefused(INTERFACE, "append", ifc.DUPLICATE_EVENT,
                                       event.event_id)
        self.events_by_id[event.event_id] = event
        return event


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Probe one tracker adapter for PLN-4's field write and use.")
    parser.add_argument("--probe", required=True, metavar="TICKET")
    parser.add_argument("--tracker", required=True, metavar="FILE:CLASS")
    parser.add_argument("--lane", required=True)
    parser.add_argument("--field", default=FIELD, metavar="NAME")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        report = probe(_load(args.tracker), args.probe, lane=args.lane,
                       field=args.field)
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "call": exc.call,
                          "detail": exc.detail}, indent=2, sort_keys=True))
        return 1
    report["ok"] = True
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
