#!/usr/bin/env python3
"""hold_eval — the owner holds, evaluated every tick (AUT-1 R8/R9, OM1-05/12).

A hold is a ledger record with a scope and typed release predicates; the
governor evaluates them **every tick**, reports what it found, releases the hold
in the tick where every predicate is met, and keeps dispatching lead-owned work
the hold does not gate. Two rules this module keeps:

  * a hold **without a predicate is refused** where it is placed
    (`AuthorityRegister.place_hold` refuses it with
    `hold_predicate_required`); this module never invents one, and a hold row it
    cannot evaluate is named, not treated as released;
  * the scope vocabulary is the shipped one (`StateCommands._scope_covers`): a
    hold on a lane covers its children, a hold on a sprint covers the sprint, and
    a hold on a ticket or an action covers exactly that. Work outside every held
    scope is not gated, so it is dispatched during the hold.

Facts are built from the caller's own reads and passed as the closed vocabulary
`core/grant_register.py` accepts (`ticket_status`, `pr_merged`, `at_green`,
`ruling_present`, `now`); a fact the mapping does not carry is unmet, never met.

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
import state_commands  # noqa: E402

INTERFACE = "Holds"
ACTIVE = ("held", "active", "pending")


class HoldRefused(RuntimeError):
    """A hold read or evaluation this module will not call done."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def active(register):
    """The active holds, read from the register; an unreadable one is a refusal."""
    try:
        holds = register.holds()
    except Exception as exc:                   # noqa: BLE001 - never "no holds"
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        raise HoldRefused("active", code,
                          "the register's holds cannot be read: %s" % (exc,)) from None
    return [one for one in holds if getattr(one, "state", None) in ACTIVE]


def register_time(text):
    """A zoned UTC stamp in the register's own spelling (UTC, no offset).

    `core/grant_register.py` accepts one spelling for `now` (`YYYY-MM-DDTHH:MM:SS`,
    UTC, no offset) and refuses the rest. The governor's times are zoned, so the
    conversion happens here, once, and a stamp it cannot read is passed through
    unchanged (the register then refuses it by name, which is the honest answer).
    """
    if not isinstance(text, str):
        return text
    for suffix in ("+00:00", "Z", "z"):
        if text.endswith(suffix):
            return text[:-len(suffix)]
    return text


def evaluate(register, facts, *, at=None):
    """Evaluate every active hold; one released in this tick is reported so.

    `facts` is the closed vocabulary, built by the caller from its own reads. A
    hold whose predicates are all met is released by the register in this call
    (one tick, not two); a hold the register will not evaluate is named with its
    code, and nothing else about it is inferred.
    """
    if not isinstance(facts, dict):
        raise HoldRefused("evaluate", ifc.ARGUMENT_MISSING,
                          "facts is a mapping keyed by predicate type")
    facts = dict(facts)
    if "now" in facts:
        facts["now"] = register_time(facts["now"])
    body = {"evaluated": [], "released": [], "still_held": [], "named": []}
    for hold in active(register):
        try:
            after = register.evaluate_hold(getattr(hold, "hold_id", ""), facts)
        except Exception as exc:               # noqa: BLE001 - named, not released
            body["named"].append(
                {"hold_id": getattr(hold, "hold_id", None),
                 "scope": getattr(hold, "scope", None),
                 "code": getattr(exc, "code", None) or type(exc).__name__,
                 "detail": str(exc)})
            continue
        row = {"hold_id": getattr(after, "hold_id", None),
               "scope": getattr(after, "scope", None),
               "state": getattr(after, "state", None),
               "predicates": [getattr(one, "predicate_type", None)
                              for one in getattr(after, "predicates", ())]}
        body["evaluated"].append(row)
        if row["state"] == "released":
            body["released"].append(row)
        else:
            body["still_held"].append(row)
    return body


def gating(holds, *, lane=None, ticket=None, action=None):
    """The first hold that covers this work, or None (the shipped scope rule)."""
    covers = state_commands.StateCommands._scope_covers
    for hold in holds or ():
        if covers(getattr(hold, "scope", None), lane, ticket, action):
            return hold
    return None


def gated(holds, *, lane=None, ticket=None, action="dispatch"):
    """True when this work is gated; the scope rule decides, never the caller."""
    return gating(holds, lane=lane, ticket=ticket, action=action) is not None


def lead_work(holds, tickets):
    """The tickets no hold gates: lead-owned work keeps running during a hold.

    `tickets` are mappings with `key` and optionally `lane`; the answer keeps
    their order and names, for each gated one, the hold that gates it.
    """
    free, held = [], []
    for row in tickets or ():
        if not isinstance(row, dict) or not row.get("key"):
            raise HoldRefused("lead_work", ifc.ARGUMENT_MISSING,
                              "a ticket names its key")
        found = gating(holds, lane=row.get("lane"), ticket=row["key"])
        if found is None:
            free.append(row)
        else:
            held.append({"key": row["key"],
                         "hold_id": getattr(found, "hold_id", None),
                         "scope": getattr(found, "scope", None)})
    return free, held
