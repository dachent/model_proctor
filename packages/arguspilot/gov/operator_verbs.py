#!/usr/bin/env python3
"""operator_verbs — the spool's two acts a person does after a restore (AUT-2,
AUT-7).

The register already holds the acts; nothing shipped could reach them:

  * `decide-grant` settles one grant the acceptance held as OUTCOME_UNKNOWN
    (`grant_register.decide_grant`). A grant goes back to **active only on the
    owner's own comment**, read from the tracker at the moment of the act
    through `owner_channel.owner_source`; the comment must name the grant. A
    **revocation may be asked by the operator**, with their own name and reason,
    and needs no owner comment. A thread that cannot be read holds the grant and
    is named (`adapter_unknown`); a comment that is not the owner's, names no
    grant or cannot be found is refused by its own code and the grant stays
    held.
  * `condition-met` records a definitional ruling's condition as met
    (`definitional.record_condition_met`): the owner's own comment names the
    ruling and the evidence, and the evidence is recorded with the time of the
    act. The ruling itself stays OPEN until `decide_definitional` closes it; an
    unread thread leaves it open and is named.

Both are spool verbs: the operator writes the request (`ops.submit`), the
governor is the only applier, and a crash after the act commits answers the
same act as a replay (`replay: true`) instead of writing it twice.

Stdlib only, Python 3.10.
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

VERB = "decide-grant"
CONDITION = "condition-met"
CALL = "AuthorityRegister"


def _payload(request):
    return request.payload if isinstance(request.payload, dict) else {}


def _text(value, call, what):
    text = value if isinstance(value, str) else ""
    if not text.strip():
        raise ifc.InterfaceRefused(
            CALL, call, ifc.ARGUMENT_MISSING,
            "%s is required for this act" % (what,))
    return text


def _decided(conn, grant_id):
    """(state_to, payload) of the last decide event on a grant, or None."""
    row = conn.execute(
        "SELECT state_to, payload FROM events WHERE entity_type='grant' "
        "AND entity_id=? AND json_extract(payload, '$.action')='decide' "
        "ORDER BY seq DESC LIMIT 1", (grant_id,)).fetchone()
    if row is None:
        return None
    try:
        body = json.loads(row["payload"] or "{}")
    except ValueError:
        return None
    return str(row["state_to"]), body if isinstance(body, dict) else {}


def decide_grant(governor, report=None, at=None):
    """The spool verb `decide-grant`: one held grant, settled by its authority."""
    def apply(conn, ledger, request):
        payload = _payload(request)
        grant_id = _text(payload.get("grant"), VERB, "the grant")
        decision = str(payload.get("decision") or "")
        if decision not in ("active", "revoked"):
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.REQUEST_INVALID,
                "%r is not a decision this act makes (active or revoked)"
                % (decision,))
        reason = _text(payload.get("reason"), VERB, "the reason")
        register = governor.register()
        held = register.grant(grant_id)          # grant_missing is its own code
        if decision == "active":
            source = _text(payload.get("source"), VERB, "the owner's comment")
            import owner_channel
            comment = owner_channel.owner_source(
                governor, source, ticket=held.scope, names=(grant_id,))
            if comment is None:
                raise ifc.InterfaceRefused(
                    CALL, VERB, ifc.ADAPTER_UNKNOWN,
                    "the owner's comments on %s cannot be read, so %s stays "
                    "held" % (held.scope, grant_id))
            actor = str(getattr(comment, "author_id", "") or "").strip()
            if not actor:
                raise ifc.InterfaceRefused(
                    CALL, VERB, ifc.ADAPTER_UNKNOWN,
                    "comment %s states no author, so no one can be named as "
                    "the owner who settled %s" % (source, grant_id))
        else:
            actor = _text(payload.get("actor"), VERB,
                          "the operator who asks for the revocation")
        try:
            decided = register.decide_grant(grant_id, decision, actor, reason)
        except ifc.InterfaceRefused as exc:
            if getattr(exc, "code", None) != ifc.ILLEGAL_TRANSITION:
                raise
            # A crash between the act and its answer leaves the request
            # queued; the next tick repeats it and reads the stored act.
            seen = _decided(conn, grant_id)
            if seen is None or seen[0] != decision or \
                    str(seen[1].get("actor") or "") != actor or \
                    str(seen[1].get("reason") or "") != reason:
                raise
            return {"verb": VERB, "request_id": request.request_id,
                    "grant": grant_id, "state": decision, "actor": actor,
                    "replay": True}
        return {"verb": VERB, "request_id": request.request_id,
                "grant": decided.grant_id, "state": decided.state,
                "actor": actor, "reason": reason}
    return apply


def condition_met(governor, report=None, at=None):
    """The spool verb `condition-met`: the owner's word and its evidence."""
    def apply(conn, ledger, request):
        payload = _payload(request)
        ruling_id = _text(payload.get("ruling"), CONDITION, "the ruling")
        source = _text(payload.get("source"), CONDITION, "the owner's comment")
        evidence = _text(payload.get("evidence"), CONDITION, "the evidence")
        register = governor.register()
        row = conn.execute(
            "SELECT condition_text FROM definitional_rulings WHERE id=?",
            (ruling_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused(
                CALL, CONDITION, ifc.ARGUMENT_MISSING,
                "no definitional ruling %r" % (ruling_id,))
        if not row["condition_text"]:
            raise ifc.InterfaceRefused(
                CALL, CONDITION, ifc.REQUEST_INVALID,
                "ruling %s has no condition to meet; it is decidable as it is"
                % (ruling_id,))
        import owner_channel
        ticket = str(request.ticket_key or "") or str(
            getattr(governor, "config", {}).get("page_ticket") or "")
        comment = owner_channel.owner_source(
            governor, source, ticket=ticket,
            names=(ruling_id, evidence))
        if comment is None:
            raise ifc.InterfaceRefused(
                CALL, CONDITION, ifc.ADAPTER_UNKNOWN,
                "the owner's comments on %s cannot be read, so %s stays open"
                % (ticket or "the project", ruling_id))
        when = str(at or governor.now())
        if when.endswith("Z"):
            when = when[:-1]
        import ledger as ledger_module
        when = ledger_module.utc_text(CALL, CONDITION, "at", when)
        try:
            body = register.record_condition_met(ruling_id, when, evidence)
        except ifc.InterfaceRefused as exc:
            if getattr(exc, "code", None) != ifc.ADJUDICATION_OPEN:
                raise
            fresh = conn.execute(
                "SELECT condition_met_at, condition_evidence FROM "
                "definitional_rulings WHERE id=?", (ruling_id,)).fetchone()
            if fresh is None or not fresh["condition_met_at"] or \
                    str(fresh["condition_evidence"] or "") != evidence:
                raise
            return {"verb": CONDITION, "request_id": request.request_id,
                    "ruling": ruling_id,
                    "condition_met_at": str(fresh["condition_met_at"]),
                    "evidence": evidence, "replay": True}
        return {"verb": CONDITION, "request_id": request.request_id,
                "ruling": ruling_id,
                "condition_met_at": body.condition_met_at,
                "evidence": body.condition_evidence}
    return apply
