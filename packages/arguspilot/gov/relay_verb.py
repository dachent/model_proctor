#!/usr/bin/env python3
"""relay_verb — the spool's two authority verbs: `relay` and `resolve` (AUT-2 R23).

A session's passed-on words reach the register here, and only here:

  * `relay` stores one relay as the register's own row: the request's **session
    id**, the session's own **sequence number**, and the **ruling** the words
    claim. A relay approves nothing and changes no ruling; two relays on one
    ruling whose words differ open a conflict, and the register holds the work
    that depends on it (`closure_scope.disputed_ruling` is the reader).
  * `resolve` closes a conflict with the **owner's own source** — the owner
    channel as it exists (a comment id `canonical_source` accepts). An agent's
    session id is not a source, so an agent's word resolves nothing: the
    register's own check refuses it.

The pattern is the spool's beside it (`upkeep.cancel`, `child_sessions.handler`):
the operator writes the request (`ops.submit`), the governor is the only applier.

Stdlib only, Python 3.10.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

VERB = "relay"
RESOLVE = "resolve"
CALL = "AuthorityRegister"


def _payload(request):
    return request.payload if isinstance(request.payload, dict) else {}


def handler(governor, report=None, at=None):
    """The spool verb `relay`: one session's passed-on words, stored as RELAYED."""
    def apply(conn, ledger, request):
        payload = _payload(request)
        ruling = payload.get("ruling")
        text = payload.get("text")
        seq = payload.get("seq")
        for name, value in (("ruling", ruling), ("text", text)):
            if not isinstance(value, str) or not value.strip():
                raise ifc.InterfaceRefused(
                    CALL, VERB, ifc.ARGUMENT_MISSING,
                    "a relay names the ruling it claims and the words it carries")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.ARGUMENT_MISSING,
                "a relay carries its session's sequence number, a whole number")
        relay = ifc.Relay(
            relay_id="relay-%s-%d" % (request.sid, seq),
            session_id=request.sid,
            session_name=str(payload.get("session_name") or request.sid),
            seq=seq, ruling_claimed=ruling.strip(), text=text,
            text_hash="")
        stored = governor.register().record_relay(relay)
        return {"verb": VERB, "request_id": request.request_id,
                "relay": stored.relay_id, "session": stored.session_id,
                "seq": stored.seq, "ruling": stored.ruling_claimed}
    return apply


def resolve(governor, report=None, at=None):
    """The spool verb `resolve`: the owner's own word ends one relay conflict."""
    def apply(conn, ledger, request):
        payload = _payload(request)
        body = governor.register().resolve_conflict(
            conflict_id=str(payload.get("conflict") or ""),
            holding_relay_id=str(payload.get("holds") or ""),
            source_id=str(payload.get("source") or ""),
            reason=str(payload.get("reason") or ""))
        return {"verb": RESOLVE, "request_id": request.request_id,
                "conflict": body.get("id") if isinstance(body, dict) else None,
                "state": body.get("state") if isinstance(body, dict) else None,
                "holds": body.get("holds_relay") if isinstance(body, dict) else None}
    return apply
