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


def at_green(conn, at_id, tree):
    """Does the tree that is landed **now** carry a passed receipt for this AT?

    The observation is a receipt the governor issued: `core/receipt_store.py`
    writes the row, its CHECKs make a passed receipt's verified tree its own tree
    and forbid a spool-supplied origin, and only the harness process can write
    `control.db` (STO-1, STO-3). So a lane's word cannot make this True, and a
    test cannot either: the fact is read from the store.

    **The landed tree is the question**, not the newest receipt of the AT: a green
    tree, then a red one, then a revert to the green tree would leave the red row
    newest and the AT false for ever on a tree it has a passed receipt for. The
    tree comes from the record `gov/at_receipts.py` keeps for the base
    (`landed()`); a red head's tree has no passed row, so the AT is false for it,
    and a revert asks about the tree that has one.

    A store that cannot be read raises, and the caller keeps the hold and names
    it (`unreadable`), never releasing on a guess. No passed receipt for that
    tree is not green: the store was read and holds no pass.
    """
    at_id = str(at_id or "").strip()
    if not at_id:
        raise HoldRefused("at_green", ifc.ARGUMENT_MISSING,
                          "the predicate names no AT id")
    if not isinstance(tree, str) or not tree:
        raise HoldRefused("at_green", ifc.ARGUMENT_MISSING,
                          "no landed tree: the fact is about a tree")
    row = conn.execute(
        "SELECT 1 FROM receipts WHERE acceptance_item=? AND tree_hash=? AND "
        "terminal_status='passed' LIMIT 1", (at_id, tree)).fetchone()
    return row is not None


def _landed(conn, target):
    """The landed-tree record for a target's base, or `None`."""
    import at_receipts
    return at_receipts.landed(conn, str(target.repo), str(target.base_ref))


def _target(governor, hold):
    """`(target, why)`: the one target whose lane or ticket the hold covers."""
    import at_receipts
    return at_receipts.target_for(governor, getattr(hold, "scope", None))


class Facts(dict):
    """The shared facts, and each hold's own reading where two can differ.

    `grant_register.evaluate_hold` refuses an unknown key, so a hold's own values
    travel beside the map (`per_hold`), never inside it: two targets on two bases
    can answer one AT differently, and the register's `at_green` map holds one
    value per AT.
    """

    per_hold = {}


def facts(governor, holds, at=None):
    """The facts the holds ask for, and the ones that could not be read."""
    conn = governor.store().connection()
    body = Facts({"now": clock.plain(at or governor.now())})
    body.per_hold = {}
    unreadable = []
    states = {}
    for row in conn.execute("SELECT key, state FROM tickets"):
        states[row["key"]] = row["state"]
    if states:
        body["ticket_status"] = states
    merged, rulings, green, per_at = {}, {}, {}, {}
    for hold in holds or ():
        hold_id = getattr(hold, "hold_id", None)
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
                target, why = _target(governor, hold)
                if why is not None:
                    unreadable.append({"fact": "at_green", "at": at_id,
                                       "hold": hold_id, "code": why["code"],
                                       "why": why["text"]})
                    continue
                try:
                    record = _landed(conn, target)
                except Exception as exc:       # noqa: BLE001 - kept, named
                    unreadable.append({"fact": "at_green", "at": at_id,
                                       "hold": hold_id,
                                       "code": getattr(exc, "code",
                                                       type(exc).__name__)})
                    continue
                if not record or not record.get("tree"):
                    unreadable.append({
                        "fact": "at_green", "at": at_id, "hold": hold_id,
                        "code": ifc.ADAPTER_UNKNOWN,
                        "why": "no landed tree is recorded for %s@%s"
                               % (target.repo, target.base_ref)})
                    continue
                if not record.get("complete"):
                    # the last complete read kept its tree, but it is not this
                    # tick's answer: the hold stays held and says so
                    unreadable.append({
                        "fact": "at_green", "at": at_id, "hold": hold_id,
                        "code": ifc.ADAPTER_UNKNOWN,
                        "tree": record.get("tree"),
                        "unreadable": True,
                        "why": "landed tree not readable now, last read %s"
                               % (record.get("last_read") or "never")})
                    continue
                try:
                    value = at_green(conn, at_id, record["tree"])
                except Exception as exc:       # noqa: BLE001 - held, named
                    unreadable.append({"fact": "at_green", "at": at_id,
                                       "hold": hold_id,
                                       "code": getattr(exc, "code",
                                                       type(exc).__name__),
                                       "why": "the recorded receipts cannot be "
                                              "read"})
                    continue
                per_at.setdefault(at_id, {})[hold_id] = value
                body.per_hold.setdefault(hold_id, {}).setdefault(
                    "at_green", {})[at_id] = value
    # one value per AT in the shared map only where every hold agrees; where two
    # bases differ, the per-hold map is the answer and the report says both
    for at_id, by_hold in per_at.items():
        distinct = set(by_hold.values())
        if len(distinct) == 1:
            green[at_id] = distinct.pop()
        else:
            body.setdefault("at_green_conflict", {})[at_id] = {
                str(hold): bool(value) for hold, value in by_hold.items()}
    if merged:
        body["pr_merged"] = merged
    if rulings:
        body["ruling_present"] = rulings
    if green:
        body["at_green"] = green
    return body, unreadable


def evaluate(register, facts_map):
    """Evaluate every active hold; those released in this call are reported."""
    if not isinstance(facts_map, dict):
        raise HoldRefused("evaluate", ifc.ARGUMENT_MISSING,
                          "facts is a mapping keyed by predicate type")
    per_hold = getattr(facts_map, "per_hold", None) or {}
    body = {"evaluated": [], "released": [], "still_held": [], "named": []}
    for hold in active(register):
        hold_id = getattr(hold, "hold_id", "")
        merged = {key: value for key, value in facts_map.items()
                  if key != "at_green_conflict"}
        merged.update((per_hold.get(hold_id) or {}))
        try:
            after = register.evaluate_hold(hold_id, merged)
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
