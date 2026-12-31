#!/usr/bin/env python3
"""directive_writeback — AUT-3#1: the owner's directive is written back before a start.

`closure_scope.dispatch_verdict` refuses a ticket whose owner directive has no
write-back (`directive_unwritten`), and `gov/scope_gate` asks that rule at every
start. Until this stage existed nothing on the shipped path ever made a directive
row or wrote one back, so an owner's directive line on a ticket turned the gate
into a permanent refusal.

One stage, one direction:

  * **the owner's line becomes a directive row.** Each of the ticket's owner
    comments (`owner_channel.owner_comments`: the configured owner account, a
    channel the platform says is not shared, never our own comment) is read with
    `owner_lines.acts_in`; a `DIRECTIVE <key>: <words>` line records the owner's
    ruling (kind `directive`) and the directive row, keyed by the comment id, so a
    second tick adds nothing. An agent's comment is not read: the owner's account
    is the filter, in `owner_comments` and in the register's own check.
  * **it is written back through the one remote writer.** One comment, under the
    natural key `bvh:directive:<id>` (STO-6: the gated writer; a crash between
    the comment and the mark leaves the key, so the next tick's lookup settles
    instead of posting a second comment), then
    `mark_directive_written_back(directive_id, comment_id)`.
  * **what cannot be read or written is held and named** (`held` with the code):
    the directive stays unwritten, and the gate keeps refusing it by name.

The stage runs **after** the dispatch: this tick's start is still refused with
`directive_unwritten` (the owner sees the reason), the write-back commits, and
the next tick starts the ticket.

Stdlib only, Python 3.10.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), os.path.dirname(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "DirectiveWriteback"
#: The natural key of one directive's write-back comment: one per directive.
KEY_PREFIX = "bvh:directive:"
#: This module is a caller, not a control of its own (CTL-1): the codes it
#: answers are `closure_scope`'s and the register's.
CONTROLS = ()


def directive_comments(governor):
    """[(ticket, comment)] — the owner comments of every target's ticket."""
    import owner_channel
    tickets = []
    for one in getattr(governor, "targets", ()) or ():
        ticket = str((one or {}).get("tracker_ticket") or "")
        if ticket and ticket not in tickets:
            tickets.append(ticket)
    found = []
    for ticket in tickets:
        for comment in owner_channel.owner_comments(governor, ticket):
            found.append((ticket, comment))
    return found


def record_directives(governor, register, at, out, found=None):
    """The owner's `DIRECTIVE` lines become rows; a second tick adds none."""
    import owner_channel
    import owner_lines
    if found is None:
        found = directive_comments(governor)
    for ticket, comment in found:
        try:
            lines = owner_lines.acts_in(comment)
        except Exception as exc:               # noqa: BLE001 - unreadable, named
            out["held"].append({"ticket": ticket, "comment": comment.comment_id,
                                "code": getattr(exc, "code", None)
                                or "comment_unreadable"})
            continue
        for line in lines:
            if line.kind != "DIRECTIVE":
                continue
            text = str(line.value or "").strip()
            if not text:
                out["held"].append({"ticket": ticket,
                                    "comment": comment.comment_id,
                                    "code": "directive_empty"})
                continue
            ruling_id = "ruling-" + str(comment.comment_id)
            if any(row.get("ruling_id") == ruling_id
                   for row in register.directives(line.ticket or ticket)):
                continue
            source = owner_channel.source_of(governor, comment.comment_id)
            register.record_ruling(ifc.Ruling(
                ruling_id=ruling_id, kind="directive", text=text, text_hash="",
                source_id=source, author_kind="owner"))
            row = register.record_directive(ruling_id, text,
                                            ticket_key=line.ticket or ticket)
            out["recorded"].append(row["id"])


def write_back(governor, register, at, out, fresh=()):
    """Every unwritten directive **row**: one comment to its own ticket, then the mark.

    The rows decide, not the comments still visible: a directive the register
    holds is written back even after the owner's comment was deleted (a deleted
    comment neither undoes the row nor locks the ticket), and a row naming
    another ticket is written to that ticket. Rows that name no ticket cannot be
    written back and are held by name.

    Directives recorded on **this** tick are left for the next one: the tick that
    first sees the owner's line refuses the start by name (`directive_unwritten`),
    the next tick writes it back and marks it, and then starts the ticket.
    """
    writer = governor.writer()
    if writer is None:
        out["held"].append({"kind": "write", "code": "writer_missing",
                            "detail": "no remote writer on this governor"})
        return
    adapter = governor.tracker
    for directive in register.unwritten_directives():
        if directive["id"] in fresh:
            continue
        if not str(directive.get("ticket_key") or ""):
            out["held"].append({"kind": "write",
                                "directive": directive["id"],
                                "code": "directive_ticket_unknown",
                                "detail": "the row names no ticket to write to"})
            continue
        _one(governor, writer, adapter, register, directive, at, out)


def _one(governor, writer, adapter, register, directive, at, out):
    import remote_writes
    ticket = str(directive.get("ticket_key") or "")
    key = KEY_PREFIX + str(directive["id"])
    body = str(directive.get("text") or "")
    shaped = getattr(adapter, "_inner", adapter)
    own = getattr(shaped, "comment_body", None)
    if not callable(own):
        own = getattr(adapter, "comment_body", None)
    if callable(own):
        call = lambda tracked, intent_key: tracked.comment(ticket, body,
                                                           intent_key)
    else:
        call = lambda tracked, intent_key: tracked.comment(
            ticket, remote_writes.body_with_key(body, intent_key), intent_key)
    try:
        outcome = writer.send(adapter, call, kind="comment", target=ticket,
                              body=body, key=key, ticket_key=ticket)
    except remote_writes.RemoteWriteRefused as exc:
        out["held"].append({"ticket": ticket, "directive": directive["id"],
                            "code": exc.code, "detail": exc.detail})
        return
    settled = str(getattr(getattr(outcome, "intent", None), "state", "") or "")
    if settled not in ("CONFIRMED", "LANDED"):
        out["held"].append({"ticket": ticket, "directive": directive["id"],
                            "code": "write_not_confirmed",
                            "detail": settled or "unrecorded"})
        return
    remote_id = str(getattr(getattr(outcome, "result", None), "remote_id",
                            "") or "")
    register.mark_directive_written_back(directive["id"],
                                        remote_id or key)
    out["written"].append({"directive": directive["id"], "comment": remote_id})


def stage(governor, report=None, at=None):
    """AUT-3#1, one pass: record, write back, mark; unreadable is held by name."""
    at = at or governor.now()
    out = {"state": "ok", "recorded": [], "written": [], "held": [], "why": None}
    try:
        register = governor.register()
        found = directive_comments(governor)
        record_directives(governor, register, at, out, found=found)
        write_back(governor, register, at, out, fresh=tuple(out["recorded"]))
    except Exception as exc:                   # noqa: BLE001 - one named hold
        out.update(state="held", why="%s: %s" % (type(exc).__name__,
                                                 str(exc)[:400]))
        out["held"].append({"code": getattr(exc, "code", None)
                            or ifc.ADAPTER_UNKNOWN})
    return out
