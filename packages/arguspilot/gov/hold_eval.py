#!/usr/bin/env python3
"""hold_eval — the owner holds, evaluated on every tick (AUT-1, B13).

A hold is a ledger record with a scope and typed release predicates. The tick
evaluates **every** active hold on **every** tick — paused, stopped or not — with
the facts the holds themselves ask for:

  * `ticket_status`, read from the ledger's tickets;
  * `pr_merged`, read through the code host for each (repo, number) a hold names;
  * `ruling_present`, read from the register's own rulings;
  * `at_green`, read from the governor's own record of a run: a **passed receipt**
    for that AT id in `control.db` (`at_green()` below; the reading is agreed in
    `RECEIPT-q.md`). A receipt the governor issued, not a lane's word — a lane
    cannot write the store. No receipt is not green; a store that cannot be read
    is unreadable, so the hold stays held and is named, never released on a guess.

A fact that cannot be read keeps its hold and is named in the answer. The scope
rule is the shipped one (`StateCommands._scope_covers`): a hold on a lane covers
its children, a hold on a sprint covers the sprint, one on a ticket or an action
covers exactly that — so work no hold scopes is dispatched during a hold.

Stdlib only, Python 3.10.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_commands  # noqa: E402

INTERFACE = "Holds"
ACTIVE = ("held", "active", "pending")


class HoldRefused(RuntimeError):
    """A hold read this module will not call done."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def active(register):
    """The active holds; an unreadable register refuses, it is never "none"."""
    try:
        holds = register.holds()
    except Exception as exc:                   # noqa: BLE001
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        raise HoldRefused("active", code,
                          "the register's holds cannot be read: %s" % (exc,)
                          ) from None
    return [one for one in holds if getattr(one, "state", None) in ACTIVE]


def facts(governor, holds, at=None):
    """The facts the holds ask for, and the ones that could not be read."""
    conn = governor.store().connection()
    body = {"now": clock.plain(at or governor.now())}
    unreadable = []
    states = {}
    for row in conn.execute("SELECT key, state FROM tickets"):
        states[row["key"]] = row["state"]
    if states:
        body["ticket_status"] = states
    merged, rulings, green = {}, {}, {}
    for hold in holds or ():
        for predicate in getattr(hold, "predicates", ()) or ():
            kind = getattr(predicate, "predicate_type", None)
            if kind == "pr_merged":
                key = getattr(predicate, "repo", "") or ""
                number = getattr(predicate, "pr_number", None)
                try:
                    view = governor.code_host.pr_state(number)
                    merged.setdefault(key, {})[number] = bool(
                        getattr(view, "merge_sha", None))
                except Exception as exc:       # noqa: BLE001 - kept, named
                    unreadable.append({"fact": "pr_merged", "repo": key,
                                       "pr": number,
                                       "code": getattr(exc, "code",
                                                       type(exc).__name__)})
            elif kind == "ruling_present":
                ruling = getattr(predicate, "ruling_id", "") or ""
                try:
                    row = conn.execute("SELECT 1 FROM rulings WHERE id=?",
                                       (ruling,)).fetchone()
                    rulings[ruling] = row is not None
                except Exception as exc:       # noqa: BLE001
                    unreadable.append({"fact": "ruling_present",
                                       "ruling": ruling,
                                       "code": getattr(exc, "code",
                                                       type(exc).__name__)})
            elif kind == "at_green":
                at_id = getattr(predicate, "at_id", "") or ""
                try:
                    green[at_id] = at_green(conn, at_id)
                except Exception as exc:       # noqa: BLE001 - held, named
                    unreadable.append({"fact": "at_green", "at": at_id,
                                       "code": getattr(exc, "code",
                                                       type(exc).__name__),
                                       "why": "the recorded receipts cannot be "
                                              "read"})
    if merged:
        body["pr_merged"] = merged
    if rulings:
        body["ruling_present"] = rulings
    if green:
        body["at_green"] = green
    return body, unreadable


def at_green(conn, at_id):
    """Is this AT green, from the governor's own record of a run (AUT-1)?

    The observation is a receipt the governor issued: `core/receipt_store.py`
    writes the row, its CHECKs make a passed receipt's verified tree its own tree
    and forbid a spool-supplied origin, and only the harness process can write
    `control.db` (STO-1, STO-3). So a lane's word cannot make this True, and a
    test cannot either: the fact is read from the store.

    A store that cannot be read raises, and the caller keeps the hold and names
    it (`unreadable`), never releasing on a guess. No receipt of the AT is not
    green: the store was read and holds no pass.

    **The newest receipt decides.** `receipts` keeps every observation of the AT
    (one row per tree, `gov/at_receipts.py`), so a head that lands red after a
    green one writes a failed row for its own tree, and the newest row is that
    one — the AT is not green any more without a row being deleted. A green
    rerun of the same tree is a later passed row and wins again.
    """
    at_id = str(at_id or "").strip()
    if not at_id:
        raise HoldRefused("at_green", ifc.ARGUMENT_MISSING,
                          "the predicate names no AT id")
    row = conn.execute(
        "SELECT terminal_status FROM receipts WHERE acceptance_item=? "
        "ORDER BY issued_at DESC, rowid DESC LIMIT 1", (at_id,)).fetchone()
    return row is not None and str(row[0]) == "passed"


def evaluate(register, facts_map):
    """Evaluate every active hold; those released in this call are reported."""
    if not isinstance(facts_map, dict):
        raise HoldRefused("evaluate", ifc.ARGUMENT_MISSING,
                          "facts is a mapping keyed by predicate type")
    body = {"evaluated": [], "released": [], "still_held": [], "named": []}
    for hold in active(register):
        try:
            after = register.evaluate_hold(getattr(hold, "hold_id", ""),
                                           facts_map)
        except Exception as exc:               # noqa: BLE001 - named, not released
            body["named"].append(
                {"hold_id": getattr(hold, "hold_id", None),
                 "scope": getattr(hold, "scope", None),
                 "code": getattr(exc, "code", None) or type(exc).__name__,
                 "detail": str(exc)[:300]})
            continue
        row = {"hold_id": getattr(after, "hold_id", None),
               "scope": getattr(after, "scope", None),
               "state": getattr(after, "state", None),
               "predicates": [getattr(one, "predicate_type", None)
                              for one in getattr(after, "predicates", ())]}
        body["evaluated"].append(row)
        (body["released"] if row["state"] == "released"
         else body["still_held"]).append(row)
    return body


def gating(holds, *, lane=None, ticket=None, action=None):
    """The first hold that covers this work, or None (the shipped scope rule)."""
    covers = state_commands.StateCommands._scope_covers
    for hold in holds or ():
        if covers(getattr(hold, "scope", None), lane, ticket, action):
            return hold
    return None


def gated(holds, *, lane=None, ticket=None, action="dispatch"):
    return gating(holds, lane=lane, ticket=ticket, action=action) is not None


def lead_work(holds, tickets):
    """The tickets no hold gates; the gated ones name the hold that gates them."""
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
