#!/usr/bin/env python3
"""dispatch — what one tick starts, wakes, holds back and closes (GOV-1/6/7, CLO-1/2).

The tick calls `tick(governor, comparison)`, and this module answers, in this
order and in one tick:

  1. **the asks** (CLO-1 R24): every open Done ask is checked against the hashes
     it was issued for; an amended acceptance text or a moved landed SHA
     withdraws the ask before anything else happens;
  2. **the release** (STO-1): a changed or unreadable release file stops every
     start this tick — the tick itself pages it;
  3. **the pause** (STO-1/GOV-6): the class quota and the disk floor, from the
     last reading, pause dispatch in the same tick it is seen;
  4. **the holds** (AUT-1): evaluated every tick, released in the tick their
     predicates are met, and only the work they scope is gated;
  5. **red main** (GOV-7): a failing run on the base branch opens a lane for it
     in this tick;
  6. **the targets** (STO-7/CFG-2): validated before any slot is taken; a target
     with an invalid config, an unwired scan, a recorded preflight refusal or a
     seat verdict that is not `ok` is refused by name;
  7. **the starts and wakes** (GOV-6): a slot is taken **before** each one, and
     the meter's refusal names the reading and the terms it used.

A lane is closed only on a read-back of its remote branch and an open pull
request at the commit the lane verified (CLO-2), and not at all while a worktree
lease for it is left (STO-2); `complete()` answers that, and `ask_done()` is the
one way an ask is recorded.

Nothing here writes outside the ledger and the state service, and nothing here
kills or starts a process by itself: the SessionHost adapter does (P3's).

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import caps  # noqa: E402
import hold_eval  # noqa: E402
import interfaces as ifc  # noqa: E402
import targets as targets_module  # noqa: E402

INTERFACE = "Dispatch"
ENTITY_PREFLIGHT = "preflight"
ENTITY_ASK = "done_ask"
ENTITY_RED = "red_main"
DONE_ASK = "done_ask:%s:%d"


class DispatchRefused(RuntimeError):
    """A dispatch this module will not perform."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


# -- the record ------------------------------------------------------------
def _append(store, conn, event):
    """One event on an entity, at the revision the entity is at (CAS by the store)."""
    revision = store.current_revision(conn, event.entity_type, event.entity_id)
    return store.append(conn, event, revision)


def record_preflight(store, conn, target_key, verdict, *, by="S7a P5", at=None,
                     detail=None):
    """One seat-preflight verdict, as the record dispatch reads (AC20).

    `verdict` is `"passed"` or `"refused"`; the latest record for a target is the
    one that decides, so a refusal that has been fixed by a later pass does not
    stop dispatch for ever.
    """
    key = str(target_key or "").strip()
    if not key:
        raise DispatchRefused("record_preflight", ifc.ARGUMENT_MISSING,
                              "no target key")
    if verdict not in ("passed", "refused"):
        raise DispatchRefused("record_preflight", ifc.REQUEST_INVALID,
                              "%r is not a verdict" % (verdict,))
    stamp = at or _now()
    number = _next(conn, ENTITY_PREFLIGHT, key)
    event = ifc.Event(event_id="preflight:%s:%d" % (key, number), kind="decision",
                      entity_type=ENTITY_PREFLIGHT, entity_id=key, at=stamp,
                      payload={"verdict": verdict, "by": by,
                               "detail": detail or ""})
    _append(store, conn, event)
    return event.payload


def preflight_verdict(conn, target_key):
    """The latest recorded verdict for a target, or None."""
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1", (ENTITY_PREFLIGHT, str(target_key))).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["payload"] or "{}")
    except ValueError:
        return {"verdict": "refused", "detail": "the record cannot be read"}


def _next(conn, entity_type, entity_id):
    row = conn.execute("SELECT COUNT(*) FROM events WHERE entity_type=? AND "
                       "entity_id=?", (entity_type, entity_id)).fetchone()
    return int(row[0] or 0) + 1


def _now(at=None):
    from release import utc_now
    return utc_now(at)


def _hash(text):
    return hashlib.sha256(str(text).encode("utf-8", "surrogatepass")).hexdigest()


# -- the asks (CLO-1 R24, CLO-2, STO-2) ------------------------------------
def asks(conn, ticket=None):
    """The latest ask per ticket, with its state."""
    sql = ("SELECT entity_id, payload, seq FROM events WHERE entity_type=?")
    args = [ENTITY_ASK]
    if ticket is not None:
        sql += " AND entity_id=?"
        args.append(str(ticket))
    sql += " ORDER BY seq"
    latest = {}
    for row in conn.execute(sql, tuple(args)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            body = {"state": "unreadable"}
        latest[row["entity_id"]] = dict(body, seq=row["seq"])
    return latest


def ask_done(store, conn, ticket, *, code_host, leases, repo, base_ref, lane,
             branch, verified_sha, acceptance, at=None):
    """Record a Done ask, but only on the read-back CLO-2 and STO-2 demand.

    The branch is read back at the commit the lane verified, an open pull request
    for it is found, and no worktree lease for the lane is left; anything else
    refuses, so a local-only lane never reads complete.
    """
    for name, value in (("ticket", ticket), ("repo", repo), ("base_ref", base_ref),
                        ("lane", lane), ("branch", branch),
                        ("verified_sha", verified_sha), ("acceptance", acceptance)):
        if not isinstance(value, str) or not value.strip():
            raise DispatchRefused("ask_done", ifc.ARGUMENT_MISSING, "no %s" % name)
    complete = complete_lane(code_host, leases, repo=repo, base_ref=base_ref,
                             lane=lane, branch=branch, verified_sha=verified_sha)
    if not complete["complete"]:
        raise DispatchRefused("ask_done", complete["code"], complete["detail"])
    stamp = _now(at)
    number = _next(conn, ENTITY_ASK, ticket)
    payload = {"state": "open", "ticket": ticket, "lane": lane, "repo": repo,
               "branch": branch, "landed": verified_sha,
               "pr": complete["pr"], "acceptance_hash": _hash(acceptance),
               "at": stamp}
    _append(store, conn, ifc.Event(
        event_id=DONE_ASK % (ticket, number), kind="decision",
        entity_type=ENTITY_ASK, entity_id=ticket, at=stamp,
        payload=payload, ticket_key=ticket))
    return payload


def complete_lane(code_host, leases, *, repo, base_ref, lane, branch,
                  verified_sha):
    """CLO-2 and STO-2: remote branch and open PR at the verified commit, no worktree left."""
    if code_host is None:
        return {"complete": False, "code": ifc.ADAPTER_UNKNOWN,
                "detail": "no code host, so nothing is read back"}
    try:
        head = code_host.read_head(branch)
    except ifc.InterfaceRefused as exc:
        return {"complete": False, "code": exc.code,
                "detail": "the branch %r cannot be read back: %s"
                          % (branch, exc.detail or exc.code)}
    if head != verified_sha:
        return {"complete": False, "code": ifc.HEAD_MOVED,
                "detail": "the remote branch %r is at %s, not the verified %s"
                          % (branch, head, verified_sha)}
    try:
        prs = code_host.list_prs(base_ref)
    except ifc.InterfaceRefused as exc:
        return {"complete": False, "code": exc.code,
                "detail": "the open pull requests cannot be read: %s"
                          % (exc.detail or exc.code)}
    found = [view for view in prs
             if getattr(view, "head_ref", None) == branch
             and getattr(view, "head_sha", None) == verified_sha]
    if not found:
        return {"complete": False, "code": ifc.ADAPTER_UNKNOWN,
                "detail": "no open pull request for %r at %s"
                          % (branch, verified_sha)}
    number = getattr(found[0], "number", None)
    try:
        view = code_host.pr_state(number)
    except ifc.InterfaceRefused as exc:
        return {"complete": False, "code": exc.code,
                "detail": "the pull request cannot be read: %s"
                          % (exc.detail or exc.code)}
    if getattr(view, "head_sha", None) != verified_sha:
        return {"complete": False, "code": ifc.HEAD_MOVED,
                "detail": "pull request %r moved to %s" % (number, view.head_sha)}
    leftover = [one for one in (leases.held() if leases is not None else ())
                if getattr(one, "kind", None) == "worktree"
                and (_under(getattr(one, "scope", ""), lane)
                     or _under(getattr(one, "owner_id", ""), lane))]
    if leftover:
        return {"complete": False, "code": ifc.LEASE_HELD,
                "detail": "a worktree lease for the lane is still held: %s"
                          % [one.lease_id for one in leftover]}
    return {"complete": True, "pr": number, "detail": "read back at %s"
            % verified_sha}


def _under(scope, lane):
    text = str(scope or "").strip().rstrip("/").casefold()
    name = str(lane or "").strip().rstrip("/").casefold()
    return bool(text) and bool(name) and (text == name
                                          or text.startswith(name + "/"))


def withdraw_ask(store, conn, ticket, *, acceptance=None, landed=None, at=None):
    """Withdraw an open ask when what it was issued for has changed (CLO-1 R24).

    The acceptance text and the landed commit are compared with the hashes the
    ask carries; a difference withdraws the ask in the tick it is seen, and the
    record says which one moved. Nothing is withdrawn when nothing changed.
    """
    current = asks(conn, ticket).get(str(ticket))
    if current is None or current.get("state") != "open":
        return None
    changed = []
    if acceptance is not None and _hash(acceptance) != current.get(
            "acceptance_hash"):
        changed.append("acceptance_text")
    if landed is not None and landed != current.get("landed"):
        changed.append("landed_sha")
    if not changed:
        return None
    stamp = _now(at)
    number = _next(conn, ENTITY_ASK, ticket)
    payload = {"state": "withdrawn", "ticket": str(ticket),
               "changed": changed, "at": stamp,
               "was": {"acceptance_hash": current.get("acceptance_hash"),
                       "landed": current.get("landed")}}
    _append(store, conn, ifc.Event(
        event_id=DONE_ASK % (ticket, number), kind="decision",
        entity_type=ENTITY_ASK, entity_id=ticket, at=stamp, payload=payload,
        ticket_key=str(ticket)))
    return payload


# -- red main (GOV-7) ------------------------------------------------------
def red_main(store, conn, code_host, *, repo, base_ref, at=None):
    """A failing run on the base branch opens a lane in this tick.

    No run for the head is `unknown`, never green. A lane is opened once per
    head: the ticket key names the commit, and the ledger refuses the second
    creation.
    """
    if code_host is None:
        return {"state": "unknown", "why": "no code host"}
    try:
        head = code_host.read_head(base_ref)
        runs = code_host.runs_for_commit(repo, head)
    except ifc.InterfaceRefused as exc:
        return {"state": "unknown", "why": "%s: %s" % (exc.code,
                                                       exc.detail or "")}
    if not runs:
        return {"state": "unknown", "why": "no run for %s" % head,
                "head": head}
    try:
        view = code_host.read_run(getattr(runs[-1], "run_id", None))
    except ifc.InterfaceRefused as exc:
        return {"state": "unknown", "why": "%s: %s" % (exc.code,
                                                       exc.detail or "")}
    status = str(getattr(view, "status", "") or "").lower()
    if status in ("success", "passed", "green"):
        return {"state": "green", "head": head}
    key = "RED-MAIN-%s" % str(head)[:8].upper()
    stamp = _now(at)
    import ledger as ledger_module
    store_ledger = ledger_module.Ledger(conn=store.connection())
    payload = {"state": "opened", "head": head, "run": getattr(view, "run_id", None),
               "status": status, "ticket": key, "at": stamp}
    if store.connection().execute("SELECT 1 FROM tickets WHERE key=?",
                                  (key,)).fetchone() is None:
        store_ledger.create_ticket(store.connection(), key,
                                   "red main: %s" % str(head)[:12], at=stamp)
        _append(store, store.connection(), ifc.Event(
            event_id="red_main:%s:1" % key, kind="decision",
            entity_type=ENTITY_RED, entity_id=key, at=stamp, payload=payload,
            ticket_key=key))
        payload["opened"] = True
    else:
        payload["opened"] = False
    return payload


# -- the tick --------------------------------------------------------------
def tick(governor, comparison, at=None, adapter=None):
    """One tick's dispatch; the governor is the tick's own object."""
    stamp = at or governor.now()
    body = {"state": "ok", "at": stamp, "started": [], "woken": [],
            "refused": [], "ready": [], "asks_withdrawn": [],
            "holds": {}, "pause": {}, "red_main": {}, "named": []}
    store = governor.store()
    conn = store.connection()
    targets = targets_module.read_all(governor.targets)
    if not targets:
        body["state"] = "no_targets"
        return body

    body["asks_withdrawn"] = _withdraw_stale(governor, conn, targets, stamp)
    if comparison is not None and getattr(comparison, "ok", None) is False:
        body["state"] = "stopped"
        body["why"] = "release_changed"
        return body

    meter = governor.meter()
    reading = meter.reading() if meter is not None else None
    decision = caps.pause(reading, at=stamp)
    body["pause"] = decision.as_dict()
    if decision.paused:
        body["state"] = "paused"
        return body

    holds = hold_eval.evaluate(governor.register(), _facts(governor, conn, stamp),
                               at=stamp)
    body["holds"] = holds
    active_holds = hold_eval.active(governor.register())

    if governor.code_host is not None:
        for target in targets[:1]:
            body["red_main"] = red_main(store, conn, governor.code_host,
                                        repo=target.repo,
                                        base_ref=target.base_ref, at=stamp)

    for target in targets:
        verdict = preflight_verdict(conn, target.key)
        if verdict is not None and verdict.get("verdict") not in (None, "passed"):
            body["refused"].append(
                {"target": target.key, "code": ifc.POLICY_REFUSED,
                 "detail": "a preflight refusal is recorded: %s"
                           % (verdict.get("detail") or verdict.get("verdict"))})
            continue
        try:
            targets_module.require_dispatchable(
                target, preflight=_seat(governor, target))
        except targets_module.TargetRefused as exc:
            body["refused"].append({"target": target.key, "code": exc.code,
                                    "detail": exc.detail})
            continue
        held = hold_eval.gating(active_holds, lane=target.lane,
                                ticket=target.tracker_ticket, action="dispatch")
        body["ready"].append({"target": target.key, "lane": target.lane,
                              "gated_by": getattr(held, "hold_id", None)})
        if held is not None:
            continue
        started = _start(governor, conn, target, meter, stamp,
                         adapter=adapter or governor.adapter)
        if started.get("state") in ("started", "woken"):
            body[started["state"]].append(started)
        else:
            body["refused"].append(started)
    if body["refused"] and not body["started"] and not body["woken"]:
        body["state"] = "refused"
    return body


def _withdraw_stale(governor, conn, targets, stamp):
    out = []
    tracker = governor.tracker
    if tracker is None:
        return out
    for ticket, ask in asks(conn).items():
        if ask.get("state") != "open":
            continue
        try:
            view = tracker.read_ticket(ticket)
        except ifc.InterfaceRefused as exc:
            out.append({"ticket": ticket, "state": "unknown",
                        "why": exc.code})
            continue
        body = getattr(view, "body", None)
        if body is None:
            out.append({"ticket": ticket, "state": "unknown",
                        "why": "the ticket carries no acceptance text"})
            continue
        withdrawn = withdraw_ask(governor.store(), conn, ticket,
                                 acceptance=body, at=stamp)
        if withdrawn is not None:
            out.append(withdrawn)
    return out


def _facts(governor, conn, stamp):
    """The hold facts this tick can read; anything else is simply absent."""
    facts = {"now": stamp}
    states = {}
    for row in conn.execute("SELECT key, state FROM tickets"):
        states[row["key"]] = row["state"]
    if states:
        facts["ticket_status"] = states
    return facts


def _seat(governor, target):
    """P5's seat verdict for this target, or None when P5 is not installed."""
    try:
        import gov
    except ImportError:            # imported flat (a test of this module)
        return None
    call = gov.hook("seats")
    if call is None:
        return None
    body = call(target)
    return body if isinstance(body, dict) else None


def _start(governor, conn, target, meter, stamp, adapter=None):
    """Take the slot, then start or wake; one refusal is one named target."""
    if adapter is None:
        return {"target": target.key, "state": "not_installed",
                "code": ifc.NOT_IMPLEMENTED,
                "detail": "no SessionHost adapter: nothing is started (P3)"}
    session = getattr(adapter, "session_for", lambda _lane: None)(target.lane)
    action = "start" if session is None else (
        "wake" if getattr(adapter, "is_idle", lambda _sid: False)(session) else None)
    if action is None:
        return {"target": target.key, "state": "running",
                "detail": "the lane's session is not idle; a running turn is "
                          "not a start"}
    session_id = session or ("%s/%s" % (target.lane, stamp))
    try:
        # the meter's own clock: its times are `Z`-zoned and a foreign spelling
        # is refused by it, so the slot is taken with the meter's own time
        slot = caps.take_slot(meter, target.lane, session_id, agent=target.lane)
    except caps.CapsRefused as exc:
        return {"target": target.key, "state": "refused", "code": exc.code,
                "detail": exc.detail}
    try:
        if action == "start":
            body = adapter.start(target, slot.slot_id)
            state = "started"
        else:
            body = adapter.wake(session_id, slot.slot_id)
            state = "woken"
    except Exception as exc:                   # noqa: BLE001 - one named target
        try:
            caps.release(meter, governor.leases(), slot)
        except caps.CapsRefused:
            pass
        return {"target": target.key, "state": "refused",
                "code": getattr(exc, "code", ifc.ADAPTER_UNKNOWN),
                "detail": str(exc)}
    return {"target": target.key, "state": state, "lane": target.lane,
            "session_id": session_id, "slot": slot.slot_id,
            "detail": body if isinstance(body, str) else ""}
