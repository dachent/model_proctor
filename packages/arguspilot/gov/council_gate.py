#!/usr/bin/env python3
"""council_gate — COU-2's round record, read before a generated plan is dispatched.

PLN-2 gives a plan two ways to be approved: the owner wrote it (it is used as it
is), or the council passed **that exact artifact**. `Ledger.plan_approved` already
asks the second question, but its answer is a bool — a governor that refuses on it
cannot say whether the round is missing, bound to another digest, edited after it
was written, or simply did not pass. This module answers in those words, and pages
once per ticket and digest, so the owner reads it rather than a loop.

The record is the ledger's own: the `plans` row for the ticket and digest, the
`plan_rounds` rows the council's runner wrote for it, and the `plan_round` event
each row was written with. A row that no longer agrees with its event was edited
after the fact, and no verdict it holds is believed.

An owner-authored plan takes no plan council (PLN-2), and this gate says `owner`
and lets it through. Anything else needs a PASS, bound to this digest, with its
reviewers — the round cap in `core/schema`'s eyes is the council's, not this gate's.

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import json

import interfaces as ifc
import ledger as ledger_module

INTERFACE = "CouncilGate"
ENTITY = "council_gate"
MIN_REVIEWERS = 2
#: The codes this gate answers with; each names the state of the record.
CODES = ("council_plan_missing", "council_missing", "council_other_digest",
         "council_edited", "council_not_passed", "council_too_few")


class CouncilGateRefused(RuntimeError):
    """A generated plan without a usable round record; `code` names which."""

    def __init__(self, code, detail=None, page=None):
        self.code = code
        self.detail = detail
        self.page = page
        super().__init__("%s: %s" % (code, detail or ""))


def _page(governor, ticket, digest, code, detail, at=None):
    """One page per ticket, digest and code: a repeated tick writes nothing."""
    store = governor.store()
    conn = store.connection()
    event_id = "%s:%s:%s:1" % (ENTITY, ticket, code)
    if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
        return event_id
    import clock
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id=event_id, kind="page", entity_type=ENTITY,
            entity_id="%s:%s" % (ticket, digest), at=clock.now(at),
            payload={"ticket_key": ticket, "digest": digest, "code": code,
                     "detail": (detail or "")[:400],
                     "why": "a generated plan is dispatched only on the council's "
                            "own PASS for its digest"}), 0)
    return event_id


def _refuse(governor, ticket, digest, code, detail, at=None):
    page = _page(governor, ticket, digest, code, detail, at)
    raise CouncilGateRefused(code, detail, page=page)


def _row_agrees(conn, row):
    """The round's row and the event written with it, compared field by field."""
    event = conn.execute(
        "SELECT payload FROM events WHERE entity_type='plan_round' AND "
        "entity_id=? ORDER BY seq LIMIT 1", (row["id"],)).fetchone()
    if event is None:
        return False
    try:
        body = json.loads(event["payload"] or "{}")
    except ValueError:
        return False
    return (body.get("plan_id") == row["plan_id"]
            and body.get("verdict") == row["verdict"]
            and body.get("round_no") == row["round_no"])


def require(governor, target, digest, at=None):
    """The round record for one plan digest, or a refusal that pages once."""
    ticket = target.tracker_ticket
    if not isinstance(digest, str) or not digest:
        # no plan seam, or a project whose plan answers no digest: there is no
        # artifact to ask the council about (PLN-3's own gate handles the rest)
        return {"state": "no_plan"}
    conn = governor.store().connection()
    plans = conn.execute(
        "SELECT * FROM plans WHERE ticket_key=? AND digest=? ORDER BY rowid",
        (ticket, digest)).fetchall()
    if not plans:
        _refuse(governor, ticket, digest, "council_plan_missing",
                "the ledger holds no plan for %s at %s"
                % (ticket, digest[:12]), at)
    if any(row["digest_source"] in ledger_module.OWNER_PLAN_SOURCES
           for row in plans):
        return {"state": "owner", "digest": digest}
    ids = {row["id"] for row in plans}
    rounds = []
    for plan_id in sorted(ids):
        rounds.extend(conn.execute(
            "SELECT * FROM plan_rounds WHERE plan_id=? ORDER BY round_no",
            (plan_id,)).fetchall())
    same = [row for row in rounds if row["artifact_hash"] == digest]
    if not same:
        if rounds:
            _refuse(governor, ticket, digest, "council_other_digest",
                    "the plan's rounds judge %s, not %s"
                    % (sorted({row["artifact_hash"][:12] for row in rounds}),
                       digest[:12]), at)
        _refuse(governor, ticket, digest, "council_missing",
                "no council round for %s at %s" % (ticket, digest[:12]), at)
    edited = [row["id"] for row in same if not _row_agrees(conn, row)]
    if edited:
        _refuse(governor, ticket, digest, "council_edited",
                "round %s was edited after it was written: its verdict is not "
                "believed" % (edited[0],), at)
    latest = max(same, key=lambda row: (int(row["round_no"]), row["id"]))
    if latest["verdict"] != "PASS":
        _refuse(governor, ticket, digest, "council_not_passed",
                "the council's latest round for %s is %r"
                % (digest[:12], latest["verdict"]), at)
    if int(latest["reviewer_count"]) < MIN_REVIEWERS:
        _refuse(governor, ticket, digest, "council_too_few",
                "the PASS for %s names %d reviewer(s), fewer than %d"
                % (digest[:12], int(latest["reviewer_count"]), MIN_REVIEWERS), at)
    return {"state": "passed", "digest": digest, "round": latest["id"],
            "round_no": int(latest["round_no"]),
            "reviewers": int(latest["reviewer_count"])}
