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
  * `at_green` — the governor's own record of **the landed tree of the hold's
    target** (`at_receipts.landed`, per repo and base), read through
    `hold_eval.at_green`: the one record `hold_eval.facts` reads for the same
    hold, so a passed receipt for the AT at that tree is the fact and no second
    tree is read (the landed record's tree is itself proved by
    `receipts.tree_of` with the governor's checkout, where the host states
    none);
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
_BAR = os.path.join(os.path.dirname(_HERE), "bar")
for _path in (_CORE, _BAR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import pr_words  # noqa: E402

INTERFACE = "LandFacts"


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
        merged = pr_words.is_merged(getattr(view, "state", ""))
        facts.setdefault("pr_merged", {}).setdefault(repo or mine,
                                                      {})[int(number)] = merged
        if not merged:
            unreadable.append({"fact": "pr_merged", "repo": repo or mine,
                               "pr": number, "unreadable": False,
                               "why": "the pull request is %r, not merged"
                                      % (getattr(view, "state", "") or "")})
    for hold, predicate in asked["at_green"]:
        at_id = str(getattr(predicate, "at_id", "") or "")
        try:
            import at_receipts
            import hold_eval
            target, why = at_receipts.target_for(
                governor, getattr(hold, "scope", None))
            if why is not None:
                unreadable.append({"fact": "at_green", "at": at_id,
                                   "hold": getattr(hold, "hold_id", None),
                                   "code": why["code"], "why": why["text"],
                                   "unreadable": True})
                continue
            record = at_receipts.landed(conn, str(target.repo),
                                        str(target.base_ref))
        except Exception as exc:                   # noqa: BLE001 - not read
            unreadable.append({"fact": "at_green", "at": at_id,
                               "code": _why(exc), "unreadable": True,
                               "why": "the landed tree was not read"})
            continue
        if not isinstance(record, dict) or not record.get("tree"):
            unreadable.append({"fact": "at_green", "at": at_id,
                               "code": ifc.ADAPTER_UNKNOWN,
                               "unreadable": True,
                               "why": "no landed tree is recorded for %s@%s"
                                      % (target.repo, target.base_ref)})
            continue
        if not record.get("complete"):
            # the record kept the last complete tree, but this read failed: the
            # fact is not met and the reason says when the tree was last read
            unreadable.append({"fact": "at_green", "at": at_id,
                               "tree": record.get("tree"),
                               "code": ifc.ADAPTER_UNKNOWN,
                               "unreadable": True,
                               "why": "landed tree not readable now, last read %s"
                                      % (record.get("last_read") or "never")})
            continue
        try:
            green = hold_eval.at_green(conn, at_id, record["tree"])
        except Exception as exc:                   # noqa: BLE001 - not read
            unreadable.append({"fact": "at_green", "at": at_id,
                               "tree": record["tree"], "code": _why(exc),
                               "unreadable": True,
                               "why": "the recorded receipts could not be read"})
            continue
        facts.setdefault("at_green", {})[at_id] = bool(green)
        if not green:
            unreadable.append({"fact": "at_green", "at": at_id,
                               "tree": record["tree"], "unreadable": False,
                               "why": "no passed receipt names this AT at the "
                                      "landed tree"})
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
