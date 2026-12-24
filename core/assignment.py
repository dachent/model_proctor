#!/usr/bin/env python3
"""assignment — PLN-4: one keyed field write, read back, and settled.

An assignment is the governor's statement that *this* worker may work *this*
ticket against *this* plan: `arguspilot.assignment/v1` over the ticket, the plan
locator, the plan digest, a nonce and an expiry, signed. It reaches the tracker
as exactly one write of one named field (`TrackerAdapter.set_field`), and three
properties are what make it usable:

  * **The digest is one that was read back.** `mint()` takes a `VerifiedPlan` —
    a locator, a digest and the digest the tracker answered with — and refuses
    when the two digests differ: an assignment over the ledger's last row is not
    an assignment (PLN-3's read-back is the only place a digest comes from).
  * **One write, one object.** The write's intent key is the assignment's own
    (`bvh:<assignment id>`, plan 4.3a item 7), so writing the same assignment
    twice returns the delivery it made, and a second *mint* under a spent key is
    refused by the interface (`DUPLICATE_EVENT`) rather than applied twice.
  * **A lost reply is settled, never repeated blindly.** A transport failure
    after the write is answered by a lookup under the same key: found means it
    landed and nothing more happens; missing means one repeat, under the same
    key, after the lookup. A second failure is a refusal that says the write is
    not settled, and no third attempt or second identity is made.

What this module does not do: it never builds a tracker (pass the gate's
adapter), never opens a store (pass the ledger) and never holds the signing key
(the caller reads it for the call, from `kvget`, and keeps it nowhere).

Refusal codes are the interface's own (R-S2-3): `policy_refused` for a plan that
was not read back and for a replay the adapter applied, `grant_missing` for a
forged or absent assignment, `grant_expired` for one past its expiry,
`version_conflict` for a plan that moved, `schema_refused` for a ticket holding
another text, `adapter_unknown` for a write that is not settled.

Stdlib only, Python 3.10.

CLI:
  python core/assignment.py --probe <ticket> --tracker <file.py:Class>
"""
import argparse
import datetime
import hashlib
import hmac
import importlib.util
import json
import os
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

# The field the assignment is written to by default: a tracker names its own,
# and a field it will not write is refused by the adapter with the name in it.
FIELD = "assignment"
DEFAULT_TTL_S = 900
MAX_TTL_S = 7 * 24 * 3600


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


@dataclass(frozen=True)
class VerifiedPlan:
    """A plan as it was read back: the locator, the digest and what the tracker
    answered. `read_back` must equal `digest`, or nothing is minted."""
    locator: str
    digest: str
    read_back: str


@dataclass(frozen=True)
class Assignment:
    """One `arguspilot.assignment/v1`."""
    assignment_id: str
    ticket_key: str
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
                "ticket_key": self.ticket_key, "locator": self.locator,
                "digest": self.digest, "nonce": self.nonce,
                "issued_at": self.issued_at, "expires_at": self.expires_at,
                "intent_key": self.intent_key}

    def text(self):
        """The field's value: one canonical JSON text, byte for byte the same
        from every process (sorted keys, no spaces, ASCII)."""
        return _canonical(self.body())


@dataclass(frozen=True)
class Written:
    """The result of one field write: what was written and how it settled."""
    state: str                       # read_back, settled
    assignment_id: str
    intent_key: str
    remote_id: str = ""
    read_back: str = ""
    detail: str = ""


@dataclass(frozen=True)
class Verified:
    """An assignment that verified: what a dispatch may bind to."""
    assignment_id: str
    ticket_key: str
    locator: str
    digest: str
    intent_key: str
    remote_id: str
    expires_at: str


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


def _sign(key, body):
    return hmac.new(key.encode("utf-8"),
                    _canonical(body).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def identity(ticket_key, locator, digest, nonce):
    """The assignment's id: one per (ticket, locator, digest, nonce). Two mints
    under one nonce share it, which is what makes the replay visible as a spent
    intent key instead of a second object."""
    seed = "\n".join((ticket_key, locator, digest, nonce))
    return "asg-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def mint(plan, *, ticket_key, nonce, key, ttl_s=DEFAULT_TTL_S, clock=None):
    """Sign one assignment over a plan that was read back.

    `plan` is a `VerifiedPlan`; a locator and a digest without the read-back are
    refused `policy_refused`, never trusted (PLN-3: never code an unpublished
    plan). `key` is the governor's signer for this call only.
    """
    if not isinstance(plan, VerifiedPlan):
        _refuse("mint", ifc.ARGUMENT_MISSING,
                "a VerifiedPlan is required: the locator, the digest and the "
                "digest the tracker answered with")
    _text("mint", "plan.locator", plan.locator)
    _text("mint", "plan.digest", plan.digest)
    if not isinstance(plan.read_back, str) or not plan.read_back.strip():
        _refuse("mint", ifc.POLICY_REFUSED,
                "the plan's digest was never read back from the tracker, so "
                "there is nothing to bind an assignment to")
    if plan.read_back.strip() != plan.digest.strip():
        _refuse("mint", ifc.POLICY_REFUSED,
                "the plan reads back %r where the ledger has %r: an assignment "
                "binds the digest that was read back, never the one supplied"
                % (plan.read_back, plan.digest))
    _text("mint", "ticket_key", ticket_key)
    _text("mint", "nonce", nonce)
    _text("mint", "key", key)
    _whole("mint", "ttl_s", ttl_s, 1, MAX_TTL_S)
    now = clock() if callable(clock) else time.time()
    assignment_id = identity(ticket_key, plan.locator, plan.digest, nonce)
    issued = format_time(now)
    expires = format_time(float(now) + ttl_s)
    body = {"schema": SCHEMA, "assignment_id": assignment_id,
            "ticket_key": ticket_key, "locator": plan.locator,
            "digest": plan.digest, "nonce": nonce, "issued_at": issued,
            "expires_at": expires, "intent_key": "bvh:" + assignment_id}
    return Assignment(signature=_sign(key, body),
                      assignment_id=assignment_id, ticket_key=ticket_key,
                      locator=plan.locator, digest=plan.digest, nonce=nonce,
                      issued_at=issued, expires_at=expires,
                      intent_key=body["intent_key"])


def _adapter(adapter, call, names):
    """A tracker the caller holds: every call this path makes must be there."""
    for name in names:
        if not callable(getattr(adapter, name, None)):
            _refuse(call, ifc.ARGUMENT_MISSING,
                    "the adapter has no %s: pass the tracker this call needs, "
                    "not %r" % (name, type(adapter).__name__))
    return adapter


def _check(one, call):
    if not isinstance(one, Assignment):
        _refuse(call, ifc.ARGUMENT_MISSING,
                "an Assignment is required, not %s" % type(one).__name__)
    for name in ("assignment_id", "ticket_key", "locator", "digest", "nonce",
                 "issued_at", "expires_at", "signature", "intent_key"):
        _text(call, name, getattr(one, name))
    return one


def settle(adapter, one, *, field=FIELD):
    """Ask the tracker whether a write under this key landed.

    Returns the `Written` for a landed write, or None when nothing is there.
    Any other answer is refused: a lookup that fails for another reason says
    nothing about the write, and a guess is what this function exists to avoid.
    """
    _check(one, "settle")
    _adapter(adapter, "settle", ("lookup_by_key",))
    try:
        found = adapter.lookup_by_key(one.intent_key)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.KEY_LOOKUP_MISSING:
            return None
        if exc.code == ifc.ADAPTER_UNKNOWN:
            _refuse("settle", ifc.ADAPTER_UNKNOWN,
                    "the tracker cannot say whether %s was written: %s"
                    % (one.assignment_id, exc.detail or exc.code))
        raise
    remote_id = getattr(found, "remote_id", "") or ""
    if not remote_id:
        _refuse("settle", ifc.SCHEMA_REFUSED,
                "the lookup for %s answered %r, not a remote object"
                % (one.intent_key, found))
    return Written("settled", one.assignment_id, one.intent_key,
                   remote_id=remote_id, read_back=one.text(),
                   detail="a lost reply, settled by a lookup under the same key")


def write(adapter, one, *, field=FIELD):
    """The one keyed field write, read back; a lost reply settled, not repeated.

    `adapter` is the tracker the caller already holds (pass the gate's); this
    module makes no second one. The value written is `Assignment.text()`, so the
    read-back is a byte comparison and a tracker that keeps another text is a
    refusal (`schema_refused`), never a success with a `mismatch` nobody reads.
    """
    _check(one, "write")
    _adapter(adapter, "write", ("set_field", "lookup_by_key"))
    _text("write", "field", field)
    value = one.text()
    try:
        delivery = adapter.set_field(one.ticket_key, field, value,
                                     one.intent_key)
    except ifc.InterfaceRefused:
        # an answer, not a lost reply: a spent key, a field the adapter will not
        # write, a missing ticket. None of them is retried here.
        raise
    except Exception as exc:                      # noqa: BLE001 - any transport
        landed = settle(adapter, one, field=field)
        if landed is not None:
            return landed
        try:
            delivery = adapter.set_field(one.ticket_key, field, value,
                                         one.intent_key)
        except ifc.InterfaceRefused:
            # an answer, not a lost reply: a spent key, a field the adapter will
            # not write, a missing ticket. The refusal is the answer.
            raise
        except Exception as again:                # noqa: BLE001
            _refuse("write", ifc.ADAPTER_UNKNOWN,
                    "%s is not settled: the first write failed (%s: %s), the "
                    "lookup found nothing, and the one repeat under the same "
                    "key failed too (%s: %s)"
                    % (one.assignment_id, type(exc).__name__, exc,
                       type(again).__name__, again))
    if not isinstance(delivery, ifc.Delivery):
        _refuse("write", ifc.SCHEMA_REFUSED,
                "set_field answered %r, not a Delivery" % (delivery,))
    if delivery.read_back != value:
        _refuse("write", ifc.SCHEMA_REFUSED,
                "the field on %s reads back %r, not the assignment that was "
                "written: no assignment reached the ticket"
                % (one.ticket_key, delivery.read_back))
    return Written("read_back", one.assignment_id, one.intent_key,
                   remote_id=delivery.remote_id or "", read_back=value)


def verify(adapter, one, *, key, now=None, plan=None):
    """Verify an assignment before a dispatch binds to it.

    Shape, then the signature (a forged body is `grant_missing`), then the
    expiry (`grant_expired`), then the plan's digest when one is given (a plan
    that moved is `version_conflict`), then the ticket: the key must be found
    there, which is the only read surface a ticket field has.
    """
    _check(one, "verify")
    _adapter(adapter, "verify", ("lookup_by_key",))
    _text("verify", "key", key)
    expected = _sign(key, one.body())
    if not hmac.compare_digest(expected, one.signature):
        _refuse("verify", ifc.GRANT_MISSING,
                "%s does not carry this governor's signature: a forged or "
                "edited assignment" % one.assignment_id)
    moment = now if now is not None else time.time()
    if isinstance(moment, bool) or not isinstance(moment, (int, float)):
        _refuse("verify", ifc.ARGUMENT_MISSING,
                "now is seconds since the epoch, or None for the clock")
    if float(moment) >= parse_time(one.expires_at):
        _refuse("verify", ifc.GRANT_EXPIRED,
                "%s expired at %s" % (one.assignment_id, one.expires_at))
    if plan is not None:
        if not isinstance(plan, VerifiedPlan):
            _refuse("verify", ifc.ARGUMENT_MISSING, "plan is a VerifiedPlan")
        if plan.digest.strip() != one.digest.strip():
            _refuse("verify", ifc.VERSION_CONFLICT,
                    "%s binds plan %r, which is not the current plan %r"
                    % (one.assignment_id, one.digest, plan.digest))
    try:
        found = adapter.lookup_by_key(one.intent_key)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.KEY_LOOKUP_MISSING:
            _refuse("verify", ifc.GRANT_MISSING,
                    "%s is not on %s: no field was written under %s"
                    % (one.assignment_id, one.ticket_key, one.intent_key))
        raise
    remote_id = getattr(found, "remote_id", "") or ""
    if not remote_id:
        _refuse("verify", ifc.SCHEMA_REFUSED,
                "the lookup for %s answered %r, not a remote object"
                % (one.intent_key, found))
    return Verified(one.assignment_id, one.ticket_key, one.locator, one.digest,
                    one.intent_key, remote_id, one.expires_at)


def record(ledger, conn, verified, *, project_id, at, request_id=None):
    """One `decision` event for the record: the assignment a dispatch bound to.

    The ledger is the one writer and computes the revision; nothing here opens
    a store or supplies a revision (LED-1).
    """
    if not isinstance(verified, Verified):
        _refuse("record", ifc.ARGUMENT_MISSING, "a Verified is required")
    _text("record", "project_id", project_id)
    _text("record", "at", at)
    payload = {"schema": SCHEMA, "project_id": project_id,
               "assignment_id": verified.assignment_id,
               "ticket_key": verified.ticket_key,
               "locator": verified.locator, "digest": verified.digest,
               "intent_key": verified.intent_key,
               "remote_id": verified.remote_id,
               "expires_at": verified.expires_at}
    if request_id:
        payload["request_id"] = request_id
    event = ifc.Event(
        event_id="assignment-" + hashlib.sha256(
            _canonical(payload).encode("utf-8")).hexdigest()[:24],
        kind="decision", entity_type="assignment",
        entity_id=verified.assignment_id, at=at, actor="governor",
        actor_role="governor", ticket_key=verified.ticket_key,
        payload=payload)
    ledger.append(conn, event,
                  ledger.current_revision(conn, "assignment",
                                          verified.assignment_id))
    row = dict(payload)
    row["event_id"] = event.event_id
    return row


# -- the probe: the replay rule through the shipped entry point ---------------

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
        _refuse("probe", ifc.ARGUMENT_MISSING,
                "%s has no %s" % (path, name))
    try:
        return factory()
    except Exception as exc:                      # noqa: BLE001
        _refuse("probe", ifc.ADAPTER_REFUSED,
                "%s() failed: %s: %s" % (name, type(exc).__name__, exc))


def probe(adapter, ticket_key, *, field=FIELD):
    """Write one value under one key, then a second value under the same key.

    The rule under test: one key makes one object, and the second write is
    refused `duplicate_event`. An adapter that applies it twice is refused
    `policy_refused` — the replay PLN-4 forbids, shown on the shipped entry
    point rather than argued from a code path.
    """
    _text("probe", "ticket_key", ticket_key)
    _text("probe", "field", field)
    value = SCHEMA + ":probe-1"
    key = "bvh:" + identity(ticket_key, "probe", "probe", "probe-1")
    try:
        first = adapter.set_field(ticket_key, field, value, key)
    except ifc.InterfaceRefused:
        raise
    except Exception as exc:                      # noqa: BLE001
        _refuse("probe", ifc.ADAPTER_REFUSED,
                "the probe's first write failed: %s: %s"
                % (type(exc).__name__, exc))
    if not isinstance(first, ifc.Delivery) or not first.remote_id:
        _refuse("probe", ifc.SCHEMA_REFUSED,
                "set_field answered %r, not a Delivery with a remote object"
                % (first,))
    again = adapter.set_field(ticket_key, field, value, key)
    if not isinstance(again, ifc.Delivery) or \
            again.remote_id != first.remote_id:
        _refuse("probe", ifc.POLICY_REFUSED,
                "one write under one key made two objects: %r, then %r"
                % (first.remote_id, getattr(again, "remote_id", None)))
    try:
        adapter.set_field(ticket_key, field, value + "-2", key)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            _refuse("probe", exc.code,
                    "a replayed write was refused as %s: %s"
                    % (exc.code, exc.detail or ""))
    else:
        _refuse("probe", ifc.POLICY_REFUSED,
                "a replayed write was applied: two writes under one key, and "
                "the second one on the ticket")
    lookup = getattr(adapter, "lookup_by_key", None)
    if lookup is None:
        _refuse("probe", ifc.ADAPTER_REFUSED,
                "the probe adapter has no lookup_by_key to read the write back")
    found = lookup(key)
    if getattr(found, "remote_id", None) != first.remote_id:
        _refuse("probe", ifc.SCHEMA_REFUSED,
                "the key %s reads back %r, not the object written"
                % (key, getattr(found, "remote_id", None)))
    return {"schema": SCHEMA, "ticket_key": ticket_key, "intent_key": key,
            "objects": 1, "refused": ifc.DUPLICATE_EVENT}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Probe one tracker adapter for PLN-4's replay rule.")
    parser.add_argument("--probe", required=True, metavar="TICKET",
                        help="the ticket the probe writes to")
    parser.add_argument("--tracker", required=True, metavar="FILE:CLASS",
                        help="the adapter the probe drives")
    parser.add_argument("--field", default=FIELD, metavar="NAME")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        report = probe(_load(args.tracker), args.probe, field=args.field)
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "call": exc.call,
                          "detail": exc.detail}, indent=2, sort_keys=True))
        return 1
    report["ok"] = True
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
