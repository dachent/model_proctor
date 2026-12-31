#!/usr/bin/env python3
"""operator_verbs — the spool's two acts a person does after a restore (AUT-2,
AUT-7).

The register already holds the acts; nothing shipped could reach them:

  * `decide-grant` settles one grant the acceptance held as OUTCOME_UNKNOWN
    (`grant_register.decide_grant`). Both decisions are the **owner's own line**,
    read from the tracker at the moment of the act through
    `owner_channel.owner_source`: it must name the grant, carry the decision as
    its own `DECIDE` line, and be written **after the restore** that held it
    (R-1) -- a revocation too. The operator may ask for the revocation (their
    name is recorded as the asker), but only the owner's later line revokes. A
    thread that cannot be read holds the grant and is named (`adapter_unknown`);
    a comment that is not the owner's, names no grant or cannot be found is
    refused by its own code and the grant stays held.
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


def _when(governor, at):
    """The act's moment in the register's one spelling (UTC, no offset)."""
    when = str(at or governor.now())
    if when.endswith("Z"):
        when = when[:-1]
    import ledger as ledger_module
    return ledger_module.utc_text(CALL, VERB, "at", when)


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
        source = _text(payload.get("source"), VERB, "the owner's comment")
        asked_by = str(payload.get("actor") or "").strip()
        register = governor.register()
        held = register.grant(grant_id)          # grant_missing is its own code
        import owner_channel
        import owner_lines
        # R-2: the ticket is the request's; the grant's scope is read by the one
        # scope reader, and a request that names another ticket settles nothing
        ticket = str(request.ticket_key or "").strip()
        scope_ticket = owner_channel.scope_ticket(held.scope)
        if scope_ticket is None:
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.REQUEST_INVALID,
                "the grant's scope %r names no tracker ticket this act can "
                "read; the owner's tracker comment cannot settle it"
                % (held.scope,))
        if ticket and ticket != scope_ticket:
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.REQUEST_INVALID,
                "the grant's scope %r is %s's; the request names %s"
                % (held.scope, scope_ticket, ticket))
        ticket = ticket or scope_ticket
        row = conn.execute(
            "SELECT created_at, source_id FROM grants WHERE id=?",
            (grant_id,)).fetchone()
        after = ((str(row["created_at"] or ""), str(row["source_id"] or ""))
                 if row is not None else None)
        comment = owner_channel.owner_source(
            governor, source, ticket=ticket, names=(grant_id,),
            kind="DECIDE", after=after)
        if comment is None:
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.ADAPTER_UNKNOWN,
                "the owner's comments on %s cannot be read, so %s stays "
                "held" % (ticket, grant_id))
        # R-1: only the owner's line written **after the restore** decides
        owner_channel.after_restore(conn, comment)
        owner = owner_channel.accounts(governor)[0]
        acts = [act for act in owner_lines.acts_in(comment, author_id=owner)
                if act.kind == "DECIDE"
                and str(act.ticket or "") == grant_id]
        states = {str(act.value or "") for act in acts}
        if len(states) != 1:
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.REQUEST_INVALID,
                "comment %s carries %d DECIDE line(s) for %s; one line "
                "names one state"
                % (getattr(comment, "comment_id", ""), len(acts), grant_id))
        line_state = states.pop()
        if line_state != decision:
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.REQUEST_INVALID,
                "the request asks %r; the owner's line says %r"
                % (decision, line_state))
        actor = str(getattr(comment, "author_id", "") or "").strip()
        if not actor:
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.ADAPTER_UNKNOWN,
                "comment %s states no author, so no one can be named as "
                "the owner who settled %s" % (source, grant_id))
        act = acts[0]
        key = owner_channel.act_key(comment, act)
        when = _when(governor, at)
        still = str(held.state or "") == "OUTCOME_UNKNOWN"
        if still and decision == "active":
            if held.expires_at is not None and str(held.expires_at) <= when:
                # R-5(b): an expired grant is not revived by the act
                raise ifc.InterfaceRefused(
                    CALL, VERB, ifc.GRANT_EXPIRED,
                    "%s ended at %s; the owner's line does not revive it"
                    % (grant_id, held.expires_at))
            live = conn.execute(
                "SELECT id FROM grants WHERE scope=? AND id<>? AND "
                "state='active' AND consumed_at IS NULL ORDER BY rowid",
                (held.scope, grant_id)).fetchall()
            if live:
                # R-5(c): one live grant per scope, as `activate_grant` holds
                raise ifc.InterfaceRefused(
                    CALL, VERB, ifc.REQUEST_INVALID,
                    "the scope %r already carries the live grant %s; revoke it "
                    "first, so one scope cannot be answered twice"
                    % (held.scope, ", ".join(str(one["id"]) for one in live)))
        if key in owner_channel.spent_keys(governor):
            # J-1: one comment line is one act; a retried request answers
            # the act it already made **while that act still stands**, and
            # another use is refused by name
            seen = _decided(conn, grant_id)
            still = str(held.state or "")
            if still == decision and seen is not None \
                    and seen[0] == decision \
                    and str(seen[1].get("actor") or "") == actor \
                    and str(seen[1].get("reason") or "") == reason:
                return {"verb": VERB, "request_id": request.request_id,
                        "grant": grant_id, "state": decision,
                        "actor": actor, "replay": True}
            raise ifc.InterfaceRefused(
                CALL, VERB, ifc.DUPLICATE_EVENT,
                "comment %s line %d already acted; the grant is %s now, so "
                "the line is spent and a new line is needed"
                % (getattr(comment, "comment_id", ""),
                   int(getattr(act, "line", 0) or 0), still or "unknown"))
        try:
            decided = register.decide_grant(grant_id, decision, actor, reason,
                                            at=when, source=source,
                                            asked_by=asked_by)
        except ifc.InterfaceRefused as exc:
            if getattr(exc, "code", None) != ifc.ILLEGAL_TRANSITION:
                raise
            # A crash between the act and its answer leaves the request
            # queued; the next tick repeats it and reads the stored act --
            # while that act still stands (AK-9): a grant revoked after it
            # answers by name, and the answer never calls it active.
            seen = _decided(conn, grant_id)
            current = str(register.grant(grant_id).state or "")
            if seen is None or seen[0] != decision or current != decision \
                    or str(seen[1].get("actor") or "") != actor \
                    or str(seen[1].get("reason") or "") != reason:
                raise
            return {"verb": VERB, "request_id": request.request_id,
                    "grant": grant_id, "state": decision, "actor": actor,
                    "replay": True}
        owner_channel.record_act(governor, conn, VERB, comment, act,
                                 at=when)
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
            "SELECT condition_text, created_at FROM definitional_rulings "
            "WHERE id=?", (ruling_id,)).fetchone()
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
        import owner_lines
        ticket = str(request.ticket_key or "") or str(
            getattr(governor, "config", {}).get("page_ticket") or "")
        comment = owner_channel.owner_source(
            governor, source, ticket=ticket, names=(ruling_id,),
            kind="MET", after=(str(row["created_at"] or ""), ""))
        if comment is None:
            raise ifc.InterfaceRefused(
                CALL, CONDITION, ifc.ADAPTER_UNKNOWN,
                "the owner's comments on %s cannot be read, so %s stays open"
                % (ticket or "the project", ruling_id))
        owner = owner_channel.accounts(governor)[0]
        acts = [act for act in owner_lines.acts_in(comment, author_id=owner)
                if act.kind == "MET" and str(act.ticket or "") == ruling_id]
        values = {str(act.value or "") for act in acts}
        if len(values) != 1:
            raise ifc.InterfaceRefused(
                CALL, CONDITION, ifc.REQUEST_INVALID,
                "comment %s carries %d MET line(s) for %s; one line names one "
                "evidence" % (getattr(comment, "comment_id", ""), len(acts),
                              ruling_id))
        line_evidence = values.pop()
        if line_evidence != evidence:
            raise ifc.InterfaceRefused(
                CALL, CONDITION, ifc.REQUEST_INVALID,
                "the request names evidence %r; the owner's line names %r"
                % (evidence, line_evidence))
        evidence = line_evidence
        act = acts[0]
        when = str(at or governor.now())
        if when.endswith("Z"):
            when = when[:-1]
        import ledger as ledger_module
        when = ledger_module.utc_text(CALL, CONDITION, "at", when)
        try:
            body = register.record_condition_met(ruling_id, when, evidence,
                                                 source=source, actor=owner)
        except ifc.InterfaceRefused as exc:
            if getattr(exc, "code", None) != ifc.ADJUDICATION_OPEN:
                raise
            fresh = conn.execute(
                "SELECT condition_met_at, condition_evidence, condition_state "
                "FROM definitional_rulings WHERE id=?", (ruling_id,)).fetchone()
            if fresh is None:
                raise
            if str(fresh["condition_state"] or "") == "CLOSED":
                # R-4(b): a closed ruling is final; a replay of the act that
                # met its condition answers nothing, by name
                raise ifc.InterfaceRefused(
                    CALL, CONDITION, ifc.ADJUDICATION_OPEN,
                    "ruling %s is closed and final" % (ruling_id,)) from None
            if not fresh["condition_met_at"] or \
                    str(fresh["condition_evidence"] or "") != evidence:
                raise
            return {"verb": CONDITION, "request_id": request.request_id,
                    "ruling": ruling_id,
                    "condition_met_at": str(fresh["condition_met_at"]),
                    "evidence": evidence, "replay": True}
        owner_channel.record_act(governor, conn, CONDITION, comment, act,
                                 at=when)
        return {"verb": CONDITION, "request_id": request.request_id,
                "ruling": ruling_id,
                "condition_met_at": body.condition_met_at,
                "evidence": body.condition_evidence}
    return apply
