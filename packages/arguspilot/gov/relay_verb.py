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
        try:
            stored = governor.register().record_relay(relay)
        except ifc.InterfaceRefused as exc:
            # A-5: a replay of the same relay (same session, sequence and words)
            # answers success -- the row it already wrote is the answer
            if getattr(exc, "code", None) != ifc.DUPLICATE_EVENT:
                raise
            replay = _same_relay(governor, request.sid, seq, text, ruling)
            if replay is None:
                raise
            return {"verb": VERB, "request_id": request.request_id,
                    "relay": replay, "session": request.sid, "seq": seq,
                    "ruling": ruling.strip(), "replay": True}
        return {"verb": VERB, "request_id": request.request_id,
                "relay": stored.relay_id, "session": stored.session_id,
                "seq": stored.seq, "ruling": stored.ruling_claimed}
    return apply


def _same_relay(governor, sid, seq, text, ruling):
    """The stored relay id when it carries the same words **and ruling**, else None."""
    try:
        register = governor.register()
        row = register.connection().execute(
            "SELECT id, text_hash, ruling_claimed FROM relays "
            "WHERE session_id=? AND seq=?", (sid, seq)).fetchone()
        import ledger as ledger_module
        digest = ledger_module.text_hash(text)
    except Exception:                          # noqa: BLE001 - no row, no replay
        return None
    if row is None or row["text_hash"] != digest \
            or str(row["ruling_claimed"] or "") != str(ruling or ""):
        return None
    return str(row["id"])


def _ruling_ticket(register, ruling):
    """The ticket the ruling's own SCOPE or WITHDRAW line names, or None."""
    import owner_lines
    try:
        row = register.connection().execute(
            "SELECT text FROM rulings WHERE id=?", (ruling,)).fetchone()
    except Exception:                          # noqa: BLE001 - no reading, no name
        return None
    if row is None or not row["text"]:
        return None
    acts = [one for one in owner_lines.acts_in_text(str(row["text"]))
            if one.kind in ("SCOPE", "WITHDRAW") and one.ticket]
    return acts[-1].ticket if acts else None


def _ruling_after(register, ruling):
    """(created_at, source_id) of the ruling a conflict stands on, or None."""
    try:
        row = register.connection().execute(
            "SELECT created_at, source_id FROM rulings WHERE id=?",
            (ruling,)).fetchone()
    except Exception:                          # noqa: BLE001 - no reading, no order
        return None
    if row is None:
        return None
    return (str(row["created_at"] or ""), str(row["source_id"] or ""))


def resolve(governor, report=None, at=None):
    """The spool verb `resolve`: the **owner's own line** ends one conflict.

    J-1: the source is read from the tracker at the moment of the act, through
    the owner channel's one guard (`owner_channel.owner_source`): a
    `<host>:comment:<id>` on this tracker, written after the ruling the conflict
    stands on, whose own line is exactly `RESOLVE <conflict> <relay>`. The line
    names the relay that holds; the command's `holds` can only agree with it. A
    thread or a line that cannot be read holds the conflict, named.
    """
    def apply(conn, ledger, request):
        import owner_channel
        import owner_lines
        payload = _payload(request)
        conflict_id = str(payload.get("conflict") or "")
        holds = str(payload.get("holds") or "")
        source = str(payload.get("source") or "")
        reason = str(payload.get("reason") or "")
        register = governor.register()
        row = conn.execute("SELECT ruling_claimed, relay_a, relay_b, created_at "
                           "FROM relay_conflicts WHERE id=?",
                           (conflict_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused(
                CALL, RESOLVE, ifc.ARGUMENT_MISSING,
                "no relay conflict %r is on the ledger" % conflict_id)
        ruling = str(row["ruling_claimed"] or "")
        ticket = (_ruling_ticket(register, ruling)
                  or str(getattr(governor, "config", {}).get("page_ticket") or ""))
        after = _ruling_after(register, ruling) or (str(row["created_at"] or ""),
                                                    "")
        comment = owner_channel.owner_source(
            governor, source, ticket=ticket, names=(conflict_id,),
            kind="RESOLVE", after=after)
        if comment is None:
            raise ifc.InterfaceRefused(
                CALL, RESOLVE, ifc.ADAPTER_UNKNOWN,
                "the owner's comments on %s cannot be read, so %s stays open"
                % (ticket or "the project", conflict_id))
        owner = owner_channel.accounts(governor)[0]
        acts = [act for act in owner_lines.acts_in(comment, author_id=owner)
                if act.kind == "RESOLVE" and str(act.ticket or "") == conflict_id]
        relays = {str(act.value or "") for act in acts}
        if len(relays) != 1:
            raise ifc.InterfaceRefused(
                CALL, RESOLVE, ifc.REQUEST_INVALID,
                "comment %s carries %d RESOLVE line(s) for %s; one line names "
                "one relay" % (getattr(comment, "comment_id", ""), len(acts),
                               conflict_id))
        holding = relays.pop()
        if holding not in (str(row["relay_a"]), str(row["relay_b"])):
            raise ifc.InterfaceRefused(
                CALL, RESOLVE, ifc.REQUEST_INVALID,
                "%r is not one of the relays of conflict %s (%r, %r)"
                % (holding, conflict_id, row["relay_a"], row["relay_b"]))
        if holds and holds != holding:
            raise ifc.InterfaceRefused(
                CALL, RESOLVE, ifc.REQUEST_INVALID,
                "the request names %r; the owner's line names %r" % (holds,
                                                                     holding))
        body = register.resolve_conflict(
            conflict_id=conflict_id, holding_relay_id=holding,
            source_id=source, reason=reason)
        owner_channel.record_act(governor, conn, RESOLVE, comment, acts[0],
                                 at=str(at or governor.now()))
        return {"verb": RESOLVE, "request_id": request.request_id,
                "conflict": body.get("id") if isinstance(body, dict) else None,
                "state": body.get("state") if isinstance(body, dict) else None,
                "holds": holding,
                "comment": str(getattr(comment, "comment_id", ""))}
    return apply
