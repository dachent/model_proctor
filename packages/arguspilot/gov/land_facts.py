#!/usr/bin/env python3
"""The machine's facts for an owner's land condition: read, never assumed.

`closure_scope.land_verdict` evaluates the register's hold against a `facts`
mapping (`core/grant_register._fact_met`): `ticket_status`, `pr_merged`,
`at_green`, `ruling_present` and `now`. This module fills **only the facts the
held predicates ask for**, each from the one place that states it:

  * `ticket_status` — the ledger's `tickets.state` for the asked key;
  * `pr_merged` — `pr_state` of exactly that pull request through the code host,
    when its repository is the governor's own (a condition naming another
    repository is not read from the wrong host);
  * `at_green` — the newest receipt for the asked acceptance item **at the tree
    of that pull request's head** (`tree_of` the head), `passed` being green:
    the bar's own rule (C5);
  * `ruling_present` — the register's `rulings` row.

A fact that cannot be read is **not met**, and the reason is returned beside the
facts so the refusal names it: a read failure never becomes a `True`, and never
a crash out of the ask path.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "LandFacts"
#: The states a platform states for a merged pull request.
MERGED = ("merged", "MERGED")


def _why(exc):
    return getattr(exc, "code", None) or type(exc).__name__


def repo_of(governor):
    """The repository this governor's code host speaks for."""
    for doc in governor.targets or ():
        if isinstance(doc, dict) and doc.get("repo"):
            return str(doc["repo"])
    return str(getattr(governor.code_host, "repo", "") or "")


def active_holds(governor, ticket):
    """The owner's holds for this ticket that are still held."""
    return [one for one in governor.register().holds(scope=ticket)
            if getattr(one, "state", "") == "held"]


def _predicates(holds):
    for hold in holds:
        for predicate in getattr(hold, "predicates", ()) or ():
            yield hold, predicate


def read(governor, ticket, *, at=None):
    """`(facts, unreadable)` for the held predicates of `ticket`, and no more."""
    holds = active_holds(governor, ticket)
    facts = {"now": clock.plain(at or governor.now())}
    unreadable = []
    if not holds:
        return facts, unreadable
    conn = governor.store().connection()
    views = {}
    asked = {"ticket_status": set(), "pr_merged": [], "at_green": [],
             "ruling_present": set()}
    for hold, predicate in _predicates(holds):
        kind = str(getattr(predicate, "predicate_type", "") or "")
        if kind == "ticket_status":
            asked["ticket_status"].add(str(predicate.ticket_key))
        elif kind == "pr_merged":
            asked["pr_merged"].append((hold, predicate))
        elif kind == "at_green":
            asked["at_green"].append((hold, predicate))
        elif kind == "ruling_present":
            asked["ruling_present"].add(str(predicate.ruling_id))
    if asked["ticket_status"]:
        states = {}
        for key in sorted(asked["ticket_status"]):
            try:
                row = conn.execute("SELECT state FROM tickets WHERE key=?",
                                   (key,)).fetchone()
            except Exception as exc:               # noqa: BLE001 - not read
                unreadable.append({"fact": "ticket_status", "ticket": key,
                                   "code": _why(exc)})
                continue
            if row is not None:
                states[key] = row["state"]
        facts["ticket_status"] = states
    mine = repo_of(governor)
    for hold, predicate in asked["pr_merged"]:
        repo = str(getattr(predicate, "repo", "") or "")
        number = getattr(predicate, "pr_number", None)
        if mine and repo and repo != mine:
            unreadable.append({"fact": "pr_merged", "repo": repo,
                               "pr": number, "code": ifc.ADAPTER_UNKNOWN,
                               "unreadable": True,
                               "why": "another repository: this governor's host "
                                      "speaks for %r" % mine})
            continue
        try:
            view = governor.code_host.pr_state(int(number))
        except Exception as exc:                   # noqa: BLE001 - not read
            unreadable.append({"fact": "pr_merged", "repo": repo or mine,
                               "pr": number, "code": _why(exc),
                               "unreadable": True})
            continue
        views[(hold.hold_id, int(number))] = view
        # The platform's own state decides: a merge commit is not a merge (an
        # open pull request states a test merge), so `merge_sha` never votes.
        merged = str(getattr(view, "state", "") or "") in MERGED
        facts.setdefault("pr_merged", {}).setdefault(repo or mine,
                                                      {})[int(number)] = merged
        if not merged:
            unreadable.append({"fact": "pr_merged", "repo": repo or mine,
                               "pr": number, "unreadable": False,
                               "why": "the pull request is %r, not merged"
                                      % (getattr(view, "state", "") or "")})
    for hold, predicate in asked["at_green"]:
        at_id = str(getattr(predicate, "at_id", "") or "")
        pair = [one for one in asked["pr_merged"] if one[0] is hold]
        if not pair:
            unreadable.append({"fact": "at_green", "at": at_id,
                               "code": ifc.ARGUMENT_MISSING,
                               "why": "the hold names no pull request, so no "
                                      "head and no tree are named"})
            continue
        number = int(pair[0][1].pr_number)
        view = views.get((hold.hold_id, number))
        if view is None:
            unreadable.append({"fact": "at_green", "at": at_id,
                               "code": ifc.ADAPTER_UNKNOWN,
                               "why": "the pull request of this hold was not "
                                      "read, so its tree is unknown"})
            continue
        head = str(getattr(view, "head_sha", "") or "")
        try:
            tree = governor.code_host.tree_of(head)
        except Exception as exc:                   # noqa: BLE001 - not read
            unreadable.append({"fact": "at_green", "at": at_id, "head": head,
                               "code": _why(exc),
                               "why": "the head's tree was not read, so no "
                                      "receipt can be placed at it"})
            continue
        green, why = _newest_receipt(conn, at_id, tree)
        facts.setdefault("at_green", {})[at_id] = green is True
        if green is not True:
            entry = {"fact": "at_green", "at": at_id, "head": head,
                     "tree": tree, "why": why}
            entry["unreadable"] = green is None
            unreadable.append(entry)
    if asked["ruling_present"]:
        present = {}
        for ruling in sorted(asked["ruling_present"]):
            try:
                row = conn.execute("SELECT 1 FROM rulings WHERE id=?",
                                   (ruling,)).fetchone()
            except Exception as exc:               # noqa: BLE001 - not read
                unreadable.append({"fact": "ruling_present", "ruling": ruling,
                                   "code": _why(exc)})
                continue
            present[ruling] = row is not None
        facts["ruling_present"] = present
    return facts, unreadable


def _newest_receipt(conn, item, tree):
    """`(True|False, why)`: the newest receipt of this item at this tree decides.

    The bar's own rule (C5): the newest receipt per acceptance item at the tree,
    and only `passed` behind it is green. `None` means the store could not be
    read — unknown, never green.
    """
    try:
        row = conn.execute(
            "SELECT terminal_status FROM receipts WHERE acceptance_item=? AND "
            "tree_hash=? ORDER BY issued_at DESC, rowid DESC LIMIT 1",
            (item, tree)).fetchone()
    except Exception as exc:                       # noqa: BLE001 - not read
        return None, "the receipt store could not be read (%s)" % _why(exc)
    if row is None:
        return False, "no receipt names %r at this tree" % item
    status = str(row["terminal_status"] or "")
    if status != "passed":
        return False, "the newest receipt of %r at this tree is %r" % (item,
                                                                       status)
    return True, ""
