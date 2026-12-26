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
#: The codes this gate answers with; each names the state of the record.
CODES = ("council_plan_missing", "council_missing", "council_other_digest",
         "council_edited", "council_not_passed", "council_too_few")


def _needed(tier):
    """How many reviewers the round must name: the council's own table.

    The tier is the ticket's admission tier (`planner.tier_of`, one source). A
    ticket whose tier nobody knows needs the **highest** count: an unknown tier
    is not a licence for a thin round. T1's one reviewer is the council's rule,
    so the gate cannot ask for two there.
    """
    import council
    counts = getattr(council, "REVIEWERS", {}) or {}
    if isinstance(tier, str) and tier in counts:
        return int(counts[tier])
    return max([int(one) for one in counts.values()] or [0])


#: The chain's answer lives on the governor, for one tick: walking it per target
#: is the cost the lead named, and one walk per tick proves the same thing. A
#: module global would carry one governor's answer into another's tick.
_CACHE_ATTR = "_council_chain"


def reset_cache(governor):
    """A new tick: the chain is walked once, on its first question."""
    setattr(governor, _CACHE_ATTR, None)


def _chain_ok(governor, store, conn):
    if getattr(governor, _CACHE_ATTR, None) is not None:
        return getattr(governor, _CACHE_ATTR)["answer"]
    try:
        store.verify_chain(conn)
        answer = None
    except ifc.InterfaceRefused as exc:
        answer = ("the ledger's chain does not recompute, so no round event is "
                  "believed (%s)" % (exc.code,))
    setattr(governor, _CACHE_ATTR, {"answer": answer})
    return answer


class CouncilGateRefused(RuntimeError):
    """A generated plan without a usable round record; `code` names which."""

    def __init__(self, code, detail=None, page=None):
        self.code = code
        self.detail = detail
        self.page = page
        super().__init__("%s: %s" % (code, detail or ""))


def _page(governor, ticket, digest, code, detail, at=None):
    """One page through the governor's own page path, keyed by ticket and digest.

    The page is a condition: `pages.open_condition` gives it a key that carries
    the code and the subject (the ticket *and* this digest, so a second bad plan
    of the same ticket is a new condition, never silence), `pages.page` posts one
    tracker comment and reads it back, and the tick's own clear closes the
    condition when no tick opens it again — which is what a PASS does.
    """
    import dispatch
    parts = [("ticket", ticket), ("digest", digest), ("code", code)]
    text = ("the council gate refused a generated plan on %s: %s for digest %s. "
            "A generated plan is dispatched on the council's own PASS for that "
            "digest; see the round record for this plan."
            % (ticket, (detail or code), (digest or "(none)")[:12]))
    return dispatch.page_condition(governor, None, code, parts, text, at)


def _refuse(governor, ticket, digest, code, detail, at=None):
    page = _page(governor, ticket, digest, code, detail, at)
    raise CouncilGateRefused(code, detail, page=page)


#: Every field the gate decides on, and the event must carry each one.
FIELDS = ("plan_id", "round_no", "verdict", "artifact_hash", "reviewer_count")


def _row_agrees(store, conn, row):
    """The round's row and the event written with it, every field the gate uses.

    The event is believed only through the chain: `verify_chain` walks it from
    the head, so an edited event is a refusal before any row is compared. A field
    the event does not carry is a refusal too — the writer adds all five
    (`Ledger.record_plan_round`), so an event without one is not this writer's.
    """
    event = conn.execute(
        "SELECT payload FROM events WHERE entity_type='plan_round' AND "
        "entity_id=? ORDER BY seq LIMIT 1", (row["id"],)).fetchone()
    if event is None:
        return "the event written with the round is gone"
    try:
        body = json.loads(event["payload"] or "{}")
    except ValueError:
        return "the event's payload is not JSON"
    for name in FIELDS:
        if name not in body:
            return "the event carries no %s" % (name,)
        if body[name] != row[name]:
            return "%s is %r in the row and %r in its event" % (
                name, row[name], body[name])
    return None


def require(governor, target, digest, at=None):
    """The round record for one plan digest, or a refusal that pages once."""
    ticket = target.tracker_ticket
    if not isinstance(digest, str) or not digest:
        # no plan seam, or a project whose plan answers no digest: there is no
        # artifact to ask the council about (PLN-3's own gate handles the rest)
        return {"state": "no_plan"}
    store = governor.store()
    conn = store.connection()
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
    store = governor.store()
    broken = _chain_ok(governor, store, conn)
    if broken is not None:
        _refuse(governor, ticket, digest, "council_edited", broken, at)
    # every round of the plan is compared with its event before a digest
    # decides anything: an edited hash must be named as an edit, not read as
    # another plan's round
    for row in rounds:
        problem = _row_agrees(store, conn, row)
        if problem is not None:
            _refuse(governor, ticket, digest, "council_edited",
                    "round %s cannot be believed: %s" % (row["id"], problem),
                    at)
    same = [row for row in rounds if row["artifact_hash"] == digest]
    if not same:
        if rounds:
            _refuse(governor, ticket, digest, "council_other_digest",
                    "the plan's rounds judge %s, not %s"
                    % (sorted({row["artifact_hash"][:12] for row in rounds}),
                       digest[:12]), at)
        _refuse(governor, ticket, digest, "council_missing",
                "no council round for %s at %s" % (ticket, digest[:12]), at)
    latest = max(same, key=lambda row: (int(row["round_no"]), row["id"]))
    import planner
    tier, _why = planner.tier_now(governor, ticket)
    needed = _needed(tier)
    if latest["verdict"] != "PASS":
        _refuse(governor, ticket, digest, "council_not_passed",
                "the council's latest round for %s is %r"
                % (digest[:12], latest["verdict"]), at)
    if int(latest["reviewer_count"]) < needed:
        _refuse(governor, ticket, digest, "council_too_few",
                "the PASS for %s names %d reviewer(s), fewer than %d (%s needs %d)"
                % (digest[:12], int(latest["reviewer_count"]), needed,
                   tier or "an unknown tier", needed), at)
    return {"state": "passed", "digest": digest, "round": latest["id"],
            "round_no": int(latest["round_no"]),
            "reviewers": int(latest["reviewer_count"])}
