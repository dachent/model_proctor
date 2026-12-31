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

The stage runs **before** the dispatch: this tick's start is still refused with
`directive_unwritten` (the owner sees the reason), the write-back commits, and
the next tick starts the ticket. A ticket whose owner words could not be read —
no account the platform can state, one shared login, a thread that failed, a
crash in the record step — is held by name, that ticket alone, and does not
start. A project that names no owner has no owner channel at all: the stage
writes nothing and the register's own rule stands.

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


def target_tickets(governor):
    """The tickets this tick's targets name, once each, in their order."""
    tickets = []
    for one in getattr(governor, "targets", ()) or ():
        ticket = str((one or {}).get("tracker_ticket") or "")
        if ticket and ticket not in tickets:
            tickets.append(ticket)
    return tickets


def record_directives(governor, register, at, out, found=None):
    """The owner's `DIRECTIVE` lines become rows; a second tick adds none.

    One row per line: the ruling id is the comment id and the line's own hash, so
    two lines are two rows and an edited line is a new row that supersedes the old
    one by name (only the current words are written back).
    """
    import clock
    import ledger as ledger_module
    import owner_channel
    import owner_lines
    if found is None:
        found = [(ticket, comment)
                 for ticket in target_tickets(governor)
                 for comment in owner_channel.owner_comments(governor, ticket)]
    for ticket, comment in found:
        try:
            lines = owner_lines.acts_in(comment)
        except Exception as exc:               # noqa: BLE001 - unreadable, named
            out["held"].append({"ticket": ticket, "kind": "unread",
                                "comment": comment.comment_id,
                                "code": getattr(exc, "code", None)
                                or "comment_unreadable"})
            continue
        acts = [line for line in lines if line.kind == "DIRECTIVE"]
        if not acts:
            continue
        try:
            source = owner_channel.source_of(governor, comment.comment_id)
        except Exception as exc:               # noqa: BLE001 - unreadable, named
            out["held"].append({"ticket": ticket, "kind": "unread",
                                "comment": comment.comment_id,
                                "code": getattr(exc, "code", None)
                                or "comment_unreadable",
                                "detail": str(exc)[:300]})
            continue
        # one row per line: the comment id and the line's own hash name it, so
        # edited words are a new row and two lines are two rows; a line whose
        # words are **current** again is a new occurrence, not the old row
        gone = register.superseded_directives()
        live = {}                              # ticket -> the ids the lines stand for
        for line in acts:
            ticket_key = line.ticket or ticket
            text = str(line.value or "").strip()
            if not text:
                out["held"].append({"ticket": ticket_key, "kind": "unread",
                                    "comment": comment.comment_id,
                                    "code": "directive_empty"})
                continue
            try:
                digest = ledger_module.text_hash(text)
                rows = register.directives_from_source(ticket_key, source)
                current = [row for row in rows if row["id"] not in gone]
                match = [row for row in current
                         if ledger_module.text_hash(row["text"]) == digest]
                if match:
                    live.setdefault(ticket_key, set()).update(
                        row["id"] for row in match)
                    continue
                prefix = "ruling-%s-%s" % (comment.comment_id, digest[:12])
                occurrence = 1 + sum(
                    1 for row in rows
                    if str(row.get("ruling_id") or "").startswith(prefix + "-"))
                ruling_id = "%s-%d" % (prefix, occurrence)
                register.record_ruling(ifc.Ruling(
                    ruling_id=ruling_id, kind="directive", text=text,
                    text_hash="", source_id=source, author_kind="owner",
                    created_at=clock.plain(at)))
                row = register.record_directive(ruling_id, text,
                                                ticket_key=ticket_key)
                out["recorded"].append(row["id"])
                live.setdefault(ticket_key, set()).add(row["id"])
            except Exception as exc:           # noqa: BLE001 - this line's ticket
                out["held"].append({"ticket": ticket_key, "kind": "unread",
                                    "code": getattr(exc, "code", None)
                                    or ifc.ADAPTER_UNKNOWN,
                                    "detail": "%s: %s" % (type(exc).__name__,
                                                          str(exc)[:400])})
                continue
        # the words the comment carries now replace the rows it carried before,
        # on every ticket it named: an edited line's old row is superseded by
        # name, and a line that moved ticket ends the old ticket's row too
        by = sorted({row_id for ids in live.values() for row_id in ids})
        if not by:
            continue
        try:
            tickets = register.directive_tickets_from_source(source)
        except Exception as exc:               # noqa: BLE001 - unreadable, named
            out["held"].append({"ticket": ticket, "kind": "unread",
                                "code": getattr(exc, "code", None)
                                or ifc.ADAPTER_UNKNOWN,
                                "detail": str(exc)[:400]})
            tickets = []
        for ticket_key in tickets:
            try:
                keep = live.get(ticket_key, set())
                for row in register.directives_from_source(ticket_key, source):
                    if row["id"] in gone or row["id"] in keep:
                        continue
                    register.supersede_directive(row["id"], by=by)
                    out["superseded"].append({"directive": row["id"],
                                              "ticket": ticket_key, "by": by})
            except Exception as exc:           # noqa: BLE001 - this ticket's hold
                out["held"].append({"ticket": ticket_key, "kind": "unread",
                                    "code": getattr(exc, "code", None)
                                    or ifc.ADAPTER_UNKNOWN,
                                    "detail": "%s: %s" % (type(exc).__name__,
                                                          str(exc)[:400])})


def write_back(governor, register, at, out, fresh=(), skip=()):
    """Every unwritten directive **row**: one comment to its own ticket, then the mark.

    The rows decide, not the comments still visible: a directive the register
    holds is written back even after the owner's comment was deleted (a deleted
    comment neither undoes the row nor locks the ticket), and a row naming
    another ticket is written to that ticket. Rows that name no ticket cannot be
    written back and are held by name. A ticket the stage could not read this
    tick (`skip`) writes nothing: the words the register holds for it may be
    stale, and the tick that reads the comment will write the current ones.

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
        ticket = str(directive.get("ticket_key") or "")
        if ticket in skip:
            continue
        if not ticket:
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
        out["held"].append({"ticket": ticket, "kind": "write",
                            "directive": directive["id"],
                            "code": exc.code, "detail": exc.detail})
        return
    settled = str(getattr(getattr(outcome, "intent", None), "state", "") or "")
    if settled not in ("CONFIRMED", "LANDED"):
        out["held"].append({"ticket": ticket, "kind": "write",
                            "directive": directive["id"],
                            "code": "write_not_confirmed",
                            "detail": settled or "unrecorded"})
        return
    remote_id = str(getattr(getattr(outcome, "result", None), "remote_id",
                            "") or "")
    register.mark_directive_written_back(directive["id"],
                                        remote_id or key)
    out["written"].append({"directive": directive["id"], "comment": remote_id})


def stage(governor, report=None, at=None):
    """AUT-3#1, one pass: read, record, write back, mark; unreadable is held.

    Each target's ticket is read once, strictly: an account the platform cannot
    state, a shared login, or a thread that cannot be read raises, and **that
    ticket** is held by name (`kind` "unread") — never mistaken for "no
    directives", and never a hold on another ticket. A crash inside the record
    step is the same ticket's hold. The stage runs **before** the dispatch, so a
    held ticket does not start this tick; the next tick reads again and starts it
    when the owner's words are read and every directive is written back.
    """
    import owner_channel
    at = at or governor.now()
    out = {"state": "ok", "recorded": [], "written": [], "held": [],
           "superseded": [], "why": None}
    try:
        register = governor.register()
        tickets = target_tickets(governor)
        named = bool(owner_channel.accounts(governor)[0])
    except Exception as exc:                   # noqa: BLE001 - one named hold
        out.update(state="held", why="%s: %s" % (type(exc).__name__,
                                                 str(exc)[:400]))
        out["held"].append({"kind": "unread",
                            "code": getattr(exc, "code", None)
                            or ifc.ADAPTER_UNKNOWN,
                            "detail": "the stage could not start: %s" % (
                                str(exc)[:400],)})
        return out
    for ticket in tickets:
        try:
            found = [(ticket, comment)
                     for comment in owner_channel.owner_comments(
                         governor, ticket, strict=True)]
            record_directives(governor, register, at, out, found=found)
        except Exception as exc:               # noqa: BLE001 - this ticket's hold
            out["held"].append({"ticket": ticket, "kind": "unread",
                                "code": getattr(exc, "code", None)
                                or ifc.ADAPTER_UNKNOWN,
                                "detail": "%s: %s" % (type(exc).__name__,
                                                      str(exc)[:400])})
    if not named:
        # a project that names no owner has no owner channel (AUT-2): the stage
        # writes nothing, and the register's own rule (`directive_unwritten`
        # until a write-back is made) stands
        if out["held"]:
            out["state"] = "held"
        return out
    unread = {str(one.get("ticket")) for one in out["held"]
              if one.get("kind") == "unread" and one.get("ticket")}
    try:
        write_back(governor, register, at, out,
                   fresh=tuple(out["recorded"]), skip=unread)
    except Exception as exc:                   # noqa: BLE001 - one named hold
        out["held"].append({"kind": "write",
                            "code": getattr(exc, "code", None)
                            or ifc.ADAPTER_UNKNOWN,
                            "detail": "the write-back could not run: %s: %s"
                            % (type(exc).__name__, str(exc)[:400])})
    if out["held"]:
        out["state"] = "held"
    return out
