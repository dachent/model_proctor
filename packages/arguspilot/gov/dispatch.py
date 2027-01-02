#!/usr/bin/env python3
"""dispatch — what one tick holds, starts, wakes, asks and closes (GOV-1/6/7, CLO).

`holds` is called by the tick **before** any pause or stop, so a hold is
evaluated on every tick (B13). `tick` then answers, in this order:

  1. **the targets** one at a time: a bad target is one named refusal and the
     others go on (B8);
  2. **the release**: a changed or unreadable release file stops every start —
     the tick has already paged it;
  3. **the pause**: the disk floor and the class quota from the reading the tick
     took itself;
  4. **the idle slots** (`caps.release_idle`): an idle retained session gives its
     slot back, an unreadable activity keeps it (AC18);
  5. **red main**, per target repository, from the required checks' own runs
     (B11);
  6. **the starts and the wakes**: each through the session adapter, which takes
     the slot **before** the create or the prompt and renames it to the host
     session id as soon as the id is known (B6, B7). A lane whose turn is running
     is *running*, not refused.

`ask_after_close` is the ask's production caller: after a session closes, the
tick takes the repo's one remote-write lease, reads the branch back and records
a Done ask only when the branch and an open pull request are at its head
(CLO-2, STO-2); `complete_lane` is the read-back it uses. `record_preflight`
records the seat verdict the tick then obeys.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import caps  # noqa: E402
import clock  # noqa: E402
import hold_eval  # noqa: E402
import lane_view  # noqa: E402
import lane_workspace  # noqa: E402
import interfaces as ifc  # noqa: E402
import pages as pages_module  # noqa: E402
import reasons  # noqa: E402
import scope_gate  # noqa: E402
import standing_rules  # noqa: E402
import targets as targets_module  # noqa: E402
import wiring  # noqa: E402

INTERFACE = "Dispatch"
ENTITY_PREFLIGHT = "preflight"
ENTITY_ASK = "done_ask"
ENTITY_RED = "red_main"
#: A start whose lane has no folder of its own: the config names no checkout.
ORDER_NO_FOLDER = "order_no_folder"
#: A start's text is its own order (`gov/lane_order.py`), built from facts; no
#: constant is sent to a lane. A wake says what happened and names that order.
DONE_ASK = "done_ask:%s:%d"
PASSED = ("success", "passed", "green")
PENDING = ("queued", "pending", "in_progress", "waiting", "requested")
#: A prompt's text hash has the form of one: a lowercase SHA-256 hexdigest (R24).
SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class DispatchRefused(RuntimeError):
    """A dispatch this module will not perform."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


# -- the record ------------------------------------------------------------
def _append(store, conn, event):
    revision = store.current_revision(conn, event.entity_type, event.entity_id)
    return store.append(conn, event, revision)


def _next(conn, entity_type, entity_id):
    row = conn.execute("SELECT COUNT(*) FROM events WHERE entity_type=? AND "
                       "entity_id=?", (entity_type, entity_id)).fetchone()
    return int(row[0] or 0) + 1


def record_preflight(store, conn, target_key, verdict, *, by="S7a P5",
                     at=None, detail=None):
    """One seat-preflight verdict; the latest record for a target decides (AC20)."""
    key = str(target_key or "").strip()
    if not key:
        raise DispatchRefused("record_preflight", ifc.ARGUMENT_MISSING,
                              "no target key")
    if verdict not in ("passed", "refused"):
        raise DispatchRefused("record_preflight", ifc.REQUEST_INVALID,
                              "%r is not a verdict" % (verdict,))
    stamp = clock.now(at)
    event = ifc.Event(event_id="preflight:%s:%d" % (key, _next(
        conn, ENTITY_PREFLIGHT, key)), kind="decision",
        entity_type=ENTITY_PREFLIGHT, entity_id=key, at=stamp,
        payload={"verdict": verdict, "by": by, "detail": detail or ""})
    _append(store, conn, event)
    return event.payload


def preflight_verdict(conn, target_key):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1",
        (ENTITY_PREFLIGHT, str(target_key))).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["payload"] or "{}")
    except ValueError:
        return {"verdict": "refused", "detail": "the record cannot be read"}


# -- the asks (CLO-1 R24, CLO-2, STO-2) ------------------------------------
def asks(conn, ticket=None):
    """The latest ask per ticket, with its state."""
    sql = "SELECT entity_id, payload FROM events WHERE entity_type=?"
    args = [ENTITY_ASK]
    if ticket is not None:
        sql += " AND entity_id=?"
        args.append(str(ticket))
    latest = {}
    for row in conn.execute(sql + " ORDER BY seq", tuple(args)):
        try:
            latest[row["entity_id"]] = json.loads(row["payload"] or "{}")
        except ValueError:
            latest[row["entity_id"]] = {"state": "unreadable"}
    return latest


def ask_done(store, conn, ticket, *, code_host, leases, repo, base_ref, lane,
             branch, verified_sha, acceptance, at=None):
    """Record a Done ask, but only on the CLO-2 and STO-2 read-back."""
    for name, value in (("ticket", ticket), ("repo", repo), ("base_ref", base_ref),
                        ("lane", lane), ("branch", branch),
                        ("verified_sha", verified_sha), ("acceptance", acceptance)):
        if not isinstance(value, str) or not value.strip():
            raise DispatchRefused("ask_done", ifc.ARGUMENT_MISSING,
                                  "no %s" % name)
    complete = complete_lane(code_host, leases, repo=repo, base_ref=base_ref,
                             lane=lane, branch=branch, verified_sha=verified_sha)
    if not complete["complete"]:
        raise DispatchRefused("ask_done", complete["code"], complete["detail"])
    import ask as ask_module
    stores = ask_module.stores_for(store, at=at)
    marker = hashlib.sha256(acceptance.encode("utf-8")).hexdigest()[:12]
    filtered = ask_module.filter_ask({"kind": "question", "questions": [{
        "id": "done:%s:%s" % (ticket, marker), "kind": "authority",
        "text": "Mark %s done for acceptance %s?" % (ticket, marker),
        "options": ["approve", "leave"], "action": "done",
        "subject": str(ticket)}]}, stores)
    if filtered["refused"]:
        raise DispatchRefused("ask_done", filtered["refused"][0]["code"],
                              filtered["refused"][0]["detail"])
    stamp = clock.now(at)
    number = _next(conn, ENTITY_ASK, ticket)
    payload = {"state": "open", "ticket": ticket, "lane": lane, "repo": repo,
               "branch": branch, "landed": verified_sha,
               "pr": complete["pr"],
               "acceptance_hash": hashlib.sha256(
                   acceptance.encode("utf-8", "surrogatepass")).hexdigest(),
               "at": stamp}
    _append(store, conn, ifc.Event(
        event_id=DONE_ASK % (ticket, number), kind="decision",
        entity_type=ENTITY_ASK, entity_id=ticket, at=stamp, payload=payload,
        ticket_key=ticket))
    return payload


def complete_lane(code_host, leases, *, repo, base_ref, lane, branch,
                  verified_sha):
    """CLO-2 and STO-2: branch and open PR at the verified commit, no worktree left."""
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
                "detail": "the remote branch is not at the verified commit"}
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
                "detail": "pull request %r moved" % (number,)}
    leftover = [one for one in (leases.held() if leases is not None else ())
                if getattr(one, "kind", None) == "worktree"
                and (_under(getattr(one, "scope", ""), lane)
                     or _under(getattr(one, "owner_id", ""), lane))]
    if leftover:
        return {"complete": False, "code": ifc.LEASE_HELD,
                "detail": "a worktree lease for the lane is still held: %s"
                          % [one.lease_id for one in leftover]}
    return {"complete": True, "pr": number,
            "detail": "read back at %s" % verified_sha}


def _under(scope, lane):
    text = str(scope or "").strip().rstrip("/").casefold()
    name = str(lane or "").strip().rstrip("/").casefold()
    return bool(text) and bool(name) and (text == name
                                          or text.startswith(name + "/"))


def withdraw_ask(store, conn, ticket, *, acceptance=None, landed=None, at=None):
    """Withdraw an open ask when the acceptance text or the landed sha moved (B12)."""
    current = asks(conn, ticket).get(str(ticket))
    if current is None or current.get("state") != "open":
        return None
    changed = []
    if acceptance is not None and hashlib.sha256(
            acceptance.encode("utf-8", "surrogatepass")).hexdigest() != \
            current.get("acceptance_hash"):
        changed.append("acceptance_text")
    if landed is not None and landed != current.get("landed"):
        changed.append("landed_sha")
    if not changed:
        return None
    stamp = clock.now(at)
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


def _withdraw_stale(governor, tickets, at):
    """Every open ask checked against what its ticket and its branch say now."""
    out = []
    conn = governor.store().connection()
    tracker = governor.tracker
    code_host = governor.code_host
    for ticket, ask in asks(conn).items():
        if ask.get("state") != "open":
            continue
        body, landed = None, None
        if tracker is not None:
            try:
                view = tracker.read_ticket(ticket)
                body = getattr(view, "body", None)
            except ifc.InterfaceRefused as exc:
                out.append({"ticket": ticket, "state": "unknown",
                            "why": exc.code})
                continue
        if code_host is not None and ask.get("branch"):
            try:
                landed = code_host.read_head(ask["branch"])
            except ifc.InterfaceRefused as exc:
                out.append({"ticket": ticket, "state": "unknown",
                            "why": exc.code})
                continue
        if body is None and landed is None:
            out.append({"ticket": ticket, "state": "unknown",
                        "why": "neither the ticket nor the branch can be read"})
            continue
        withdrawn = withdraw_ask(governor.store(), conn, ticket,
                                 acceptance=body, landed=landed, at=at)
        if withdrawn is not None:
            out.append(withdrawn)
    return out


def ask_after_close(governor, sid, at=None):
    """The ask's production caller, after a session closed (B14).

    The repo's one remote-write lease is taken for the read-back, so two
    governors cannot record an ask for one repo at once; the branch is the one
    the session's lease names, and the commit is that branch's head as the code
    host answers it at close (a receipt-bound commit, S-PLN, narrows it later).
    """
    conn = governor.store().connection()
    row = conn.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
    if row is None:
        return {"state": "no_row"}
    target = _target_for(governor, row["lane"])
    if target is None:
        return {"state": "no_target", "lane": row["lane"]}
    # W10: the branch is the one the run binding wrote, never the lease's scope
    bound = conn.execute("SELECT branch FROM tickets WHERE key=?",
                         (target.tracker_ticket,)).fetchone()
    branch = (bound["branch"] or "").strip() if bound is not None else ""
    if not branch or governor.code_host is None:
        return {"state": "unknown", "detail": "no branch or no code host",
                "lane": row["lane"]}
    holder = None
    try:
        holder = caps.remote_write(governor.leases(), target.repo,
                                   "governor/ask", _processes(), 60)
    except caps.CapsRefused as exc:
        return {"state": "refused", "code": exc.code, "detail": exc.detail}
    try:
        head = governor.code_host.read_head(branch)
        viewed = governor.tracker.read_ticket(target.tracker_ticket) \
            if governor.tracker is not None else None
        acceptance = getattr(viewed, "body", None) or ""
        if not acceptance:
            return {"state": "unknown",
                    "detail": "the ticket carries no acceptance text"}
        # WIRE-A: the owner's land condition, judged before the ask is sent; the
        # facts are the machine's and an unmet condition sends nothing
        try:
            land = wiring.closure_complete(governor, target.tracker_ticket,
                                           at=at)
        except Exception as exc:               # noqa: BLE001 - typed or unmet
            code = getattr(exc, "code", None) or ifc.POLICY_REFUSED
            return {"state": "refused", "code": code,
                    "detail": "the land condition is not met, so the Done ask is "
                              "not sent: %s" % (str(getattr(exc, "detail", "")
                                                    or exc)[:300],),
                    "ticket": target.tracker_ticket}
        released = _release_lane(governor, target, head, at)
        ask = ask_done(governor.store(), conn, target.tracker_ticket,
                       code_host=governor.code_host, leases=governor.leases(),
                       repo=target.repo, base_ref=target.base_ref,
                       lane=target.lane, branch=branch, verified_sha=head,
                       acceptance=acceptance, at=at)
        return {"state": "asked", "ticket": target.tracker_ticket,
                "pr": ask.get("pr"), "land": land, "workspace": released}
    except (DispatchRefused, ifc.InterfaceRefused) as exc:
        return {"state": "refused", "code": getattr(exc, "code",
                                                    type(exc).__name__),
                "detail": str(exc)[:400]}
    finally:
        if holder is not None:
            try:
                governor.leases().release(holder.lease_id, holder.owner_id,
                                          "the ask was recorded")
            except ifc.InterfaceRefused:
                pass


def _release_lane(governor, target, head, at=None):
    """The lane's lease back, and its folder when the work is on the remote.

    Called once the branch and its pull request are read back at `head`:
    `complete_lane` refuses while the lane's worktree lease is held (STO-2), so
    the lease goes before the Done ask. `lane_workspace.release` removes the
    folder only when it is clean and its HEAD is on the remote branch; anything
    else keeps it, names the reason, and loses nothing.
    """
    if not lane_workspace.placed(governor, clone=_prepared(governor)):
        return None
    return lane_workspace.release(governor, target.lane, at=at)


def _processes():
    return (ifc.ProcessIdentity.current(),)


def _target_for(governor, lane):
    for doc in governor.targets or ():
        if isinstance(doc, dict) and doc.get("lane") == lane:
            try:
                return targets_module.read(doc)
            except targets_module.TargetRefused:
                return None
    return None


def _finished_at(view):
    """A run's finish time as text, when the host names one (else empty).

    The frozen `RunView` carries no time (R-S2-1: only S-PLN extends the
    interface), so a host that names none is ordered by its run id alone: the
    answer never depends on the order the runs arrived in.
    """
    for name in ("finished_at", "ended_at", "updated_at", "created_at"):
        value = getattr(view, name, None)
        if isinstance(value, str) and value:
            return value
    return ""


# -- red main (GOV-7, B11) -------------------------------------------------
#: The lane a red main's ticket is dispatched on: the ticket's name under one
#: prefix, so a restart finds the same lane and starts nothing twice.
REPAIR_LANE = "repair/%s"


def red_main(store, conn, code_host, *, repo, base_ref, at=None):
    """The newest finished run of every required check on the head (B11).

    `pending` is pending, a required check with no run is `unknown` and named,
    and only a finished run that failed makes the head red. A lane is opened once
    per head; the ticket key names the commit.
    """
    if code_host is None:
        return {"state": "unknown", "repo": repo, "why": "no code host"}
    try:
        head = code_host.read_head(base_ref)
        required = list(code_host.required_checks(base_ref) or ())
        runs = list(code_host.runs_for_commit(repo, head) or ())
    except ifc.InterfaceRefused as exc:
        return {"state": "unknown", "repo": repo,
                "why": "%s: %s" % (exc.code, exc.detail or "")}
    if not required:
        return {"state": "unknown", "repo": repo, "head": head,
                "why": "the branch asks for no required check"}
    verdicts, missing, pending = {}, [], []
    for name in required:
        mine = [run for run in runs if name in tuple(getattr(run, "jobs", ()) or ())]
        if not mine:
            missing.append(name)
            continue
        finished, waiting = [], []
        unreadable = False
        for run in mine:
            try:
                view = code_host.read_run(getattr(run, "run_id", None))
            except ifc.InterfaceRefused:
                unreadable = True
                continue
            status = str(getattr(view, "status", "") or "").lower()
            if status in PENDING:
                waiting.append((_finished_at(view), str(getattr(view, "run_id",
                                                                "")), status))
            else:
                finished.append((_finished_at(view), str(getattr(view, "run_id",
                                                                  "")), status))
        if not finished:
            if waiting:
                # only a run still going: nothing is decided for this check yet
                pending.append(name)
            elif unreadable:
                missing.append(name)
            else:
                missing.append(name)
            continue
        # the newest **finished** run decides, by its finish time and then its
        # id, never by the order the list came in (W13); a run still going
        # beside it changes nothing
        newest = sorted(finished, key=lambda one: (one[0], one[1]))[-1]
        verdicts[name] = newest[2]
    failed = sorted(name for name, status in verdicts.items()
                    if status not in PASSED)
    body = {"state": "green", "repo": repo, "head": head,
            "verdicts": verdicts, "missing": missing, "pending": pending}
    if failed:
        # one hyphen: `ticket_key`'s shape (`REDMAIN-D6F07F4E`), and one place
        key = "REDMAIN-%s" % str(head)[:8].upper()
        stamp = clock.now(at)
        body.update(state="red", ticket=key, failed=failed)
        if conn.execute("SELECT 1 FROM tickets WHERE key=?", (key,)).fetchone() \
                is None:
            import ledger as ledger_module
            ledger_module.Ledger(conn=conn).create_ticket(
                conn, key, "red main: %s" % str(head)[:12], at=stamp)
            _append(store, conn, ifc.Event(
                event_id="red_main:%s:1" % key, kind="decision",
                entity_type=ENTITY_RED, entity_id=key, at=stamp,
                ticket_key=key,
                payload={"repo": repo, "head": head, "failed": failed,
                         "at": stamp}))
            body["opened"] = True
        else:
            body["opened"] = False
        return body
    if pending:
        body["state"] = "pending"
    elif missing:
        body["state"] = "unknown"
        body["why"] = "no run for %s" % ", ".join(missing)
    elif not verdicts:
        body["state"] = "unknown"
    return body


def repair_target(governor, red):
    """The red main's ticket as a target: a lane of its own, the same repo and base.

    GOV-7: a red main becomes a ticketed lane. The ticket is the ledger's
    (`REDMAIN-<head>`), so the lane is derived from it and from the target that
    read the head: nothing here is a second configuration, and every gate a
    configured target meets is met by the document `targets.read` answers.
    """
    ticket = str((red or {}).get("ticket") or "")
    if not ticket:
        raise DispatchRefused("repair", ifc.ARGUMENT_MISSING,
                              "the red verdict names no ticket")
    document = None
    for one in governor.targets or ():
        if isinstance(one, dict) and one.get("key") == red.get("target"):
            document = one
            break
    if document is None:
        raise DispatchRefused("repair", ifc.ARGUMENT_MISSING,
                              "the red verdict names no target of this governor")
    lane = REPAIR_LANE % ticket
    return targets_module.read(dict(document, key=lane, lane=lane,
                                    tracker_ticket=ticket))


def _repair_lanes(governor, body, active_holds, stamp, *, cache=None,
                  report=None):
    """GOV-7: the ticket a red main opened is dispatched on its own lane, once.

    The decision is `_one_target`'s — the lane view, the ticket's own state, the
    incident gate, the settings, an owner's hold, the board, the scope gate, the
    cap, the seat, the plan and the model roster — so no gate is loosened for a
    repair lane. A gate that refuses it is paged once, by name, because a repair
    ticket with no lane is the owner's to know; a ticket the board never offered
    is recorded and not paged (nothing refused the lane, the board never held the
    ticket). Once: the lane is derived from the ticket, so a later tick (a
    restart included) finds it in the store and starts nothing; an idle repair
    lane is not woken by this stage.
    """
    seen = set()
    for red in list(body.get("red_main") or ()):
        if not isinstance(red, dict) or red.get("state") != "red":
            continue
        ticket = str(red.get("ticket") or "")
        if not ticket or ticket in seen:
            continue
        seen.add(ticket)
        ok, target = _guarded("repair target %s" % ticket, repair_target,
                              governor, red)
        if not ok:
            body["repair"].append({"ticket": ticket, "state": "refused",
                                   "code": target.code,
                                   "detail": target.detail})
            continue
        ok, mine = _guarded("repair view %s" % target.lane, lane_view.read,
                            governor, [target.lane])
        if not ok:
            body["repair"].append({"ticket": ticket, "lane": target.lane,
                                   "state": "unknown", "code": mine.code,
                                   "detail": mine.detail})
            continue
        state = lane_view.of(mine, target.lane).state
        if state != lane_view.NONE:
            body["repair"].append({"ticket": ticket, "lane": target.lane,
                                   "state": "already", "lane_state": state})
            continue
        # the ticket the board never offered is not a lane this tick may ask a
        # gate about: the ledger holds it and `body["repair"]` names why, and no
        # page is owed because nothing refused the lane (TRK-1: an unknown ticket
        # is not a ready one)
        state, why = reasons.quiet_ticket(governor.tracker, ticket)
        if why is not None or reasons.is_quiet(state, governor.tracker):
            body["repair"].append({"ticket": ticket, "lane": target.lane,
                                   "state": "no_ticket",
                                   "code": why or str(state)})
            continue
        verdict = wiring.target_verdict(governor, target,
                                        (cache or {}).get("readiness"))
        if verdict is not None:
            body["repair"].append({"ticket": ticket, "lane": target.lane,
                                   "state": verdict.get("state"),
                                   "code": verdict.get("code")})
            continue
        one = _decide(governor, target, mine, active_holds, stamp,
                      models=body.get("models"), cache=cache or {},
                      report=report)
        body["repair"].append({"ticket": ticket, "lane": target.lane,
                               "state": one.get("state"),
                               "code": one.get("code")})
        for name in ("started", "woken", "running", "ready"):
            if one.get("state") == name:
                body[name].append(one)
                break
        else:
            if one.get("state") == "refused":
                body["refused"].append(one)
            else:
                body["no_start"].append(one)
        if one.get("state") != "started":
            _page_repair(governor, report, ticket, target.lane, one, stamp)
    return body


def _page_repair(governor, report, ticket, lane, one, at):
    """One page for a repair ticket that has no lane, naming the gate (GOV-7)."""
    state = str(one.get("state") or "no_start")
    code = str(one.get("code") or "")
    # a page names a code the interfaces hold, never a gate's free wording
    said = code if code in ifc.CODES else "unnamed"
    page_condition(governor, report, "repair_lane_refused", [
        ("ticket", ticket), ("lane", lane), ("code", said), ("state", state)],
        "The red main's repair ticket %s has no lane: %s answered %s (%s). "
        "Nothing is dispatched to it until that gate clears; the ticket stands."
        % (ticket, said, state, "refused" if one.get("state") == "refused"
           else "no start"), at)


# -- the model roster (n2 b) ----------------------------------------------
CATALOG = os.path.join(_REPO, "harnesses", "kimi-code", "delegate", "catalog.py")
ROSTER_TIMEOUT = 120


def roster(timeout=ROSTER_TIMEOUT, catalog=None):
    """The model ids, from the shipped catalog run as its own process.

    A fault of any kind is one typed refusal: a catalog that cannot be started,
    times out, exits non-zero, prints no JSON or names no model gives no roster,
    and no roster means no start.
    """
    path = catalog or CATALOG
    import py_start
    try:
        done = subprocess.run(
            py_start.start(sys.executable, path, ["--json"],
                           extra_flags=("-X", "utf8"),
                           root=py_start.tree_root(__file__)),
            capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise DispatchRefused("roster", ifc.ADAPTER_UNKNOWN,
                              "the catalog did not answer within %ss" % timeout
                              ) from None
    except OSError as exc:
        raise DispatchRefused("roster", ifc.ADAPTER_UNKNOWN,
                              "the catalog cannot be started (%s)"
                              % type(exc).__name__) from None
    if done.returncode != 0:
        raise DispatchRefused("roster", ifc.ADAPTER_REFUSED,
                              "the catalog exited %d: %s"
                              % (done.returncode,
                                 (done.stderr or "").strip()[-300:]))
    try:
        body = json.loads(done.stdout)
    except ValueError:
        raise DispatchRefused("roster", ifc.REQUEST_INVALID,
                              "the catalog printed no JSON") from None
    models = [one.get("model") for one in body.get("models") or ()
              if isinstance(one, dict) and one.get("model")]
    if not models:
        raise DispatchRefused("roster", ifc.ARGUMENT_MISSING,
                              "the catalog names no model")
    return sorted(set(models))


# -- W8's one boundary -----------------------------------------------------
class Failure(NamedTuple):
    """One stage's or one target's failure, named and recorded in the tick."""

    call: str
    code: str
    detail: str
    origin: str = None          # the call the exception named, when it names one

    def as_dict(self):
        return {"call": self.call, "code": self.code, "detail": self.detail,
                "origin": self.origin}


def _guarded(call, function, *args, **kwargs):
    """Run one stage behind one boundary: any Exception is a named failure.

    `KeyboardInterrupt` and `SystemExit` pass — they are not the stage's fault
    but the process's. The boundary never turns a failure into a success and
    never frees a slot: the caller decides what a failure means for its stage.
    """
    try:
        return True, function(*args, **kwargs)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:                   # noqa: BLE001 - one named failure
        return False, Failure(str(call),
                              getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                              "%s: %s" % (type(exc).__name__, str(exc)[:400]),
                              getattr(exc, "call", None))


def _key_of(document):
    """A target document's key, whatever the document turned out to be."""
    try:
        if isinstance(document, dict):
            return document.get("key")
    except Exception:                          # noqa: BLE001 - an unreadable doc
        pass
    return None


# -- the tick's two stages -------------------------------------------------
def holds(governor, report, at=None):
    """Every hold, every tick, before any pause or stop (B13)."""
    active = hold_eval.active(governor.register())
    facts_map, unreadable = hold_eval.facts(governor, active, at=at)
    body = hold_eval.evaluate(governor.register(), facts_map)
    body["unreadable"] = unreadable
    body["active"] = [getattr(one, "hold_id", None) for one in active]
    # GOV-4 through AUT-1: a hold on the action `stop` ends the lanes it covers
    import upkeep
    body["stop"] = upkeep.stop_held(governor, report, active, at=at)
    return body


def tick(governor, report, comparison, at=None):
    """One tick's dispatch: every decision from the lane view (W1-W6, B8)."""
    stamp = at or governor.now()
    conn = governor.store().connection()
    body = {"state": "ok", "at": stamp, "targets": [], "ready": [],
            "started": [], "woken": [], "prompted": [], "running": [],
            "refused": [], "red_main": [], "idle": {}, "asks_withdrawn": [],
            "named": [], "settled": [], "orphans": {}, "no_start": [],
            "reasons": [], "lanes": {}, "repair": []}
    good = []
    for index, document in enumerate(governor.targets or ()):
        ok, value = _guarded("target[%d]" % index, targets_module.read, document)
        if ok:
            good.append(value)
        else:
            body["refused"].append({"target": _key_of(document),
                                    "code": value.code, "detail": value.detail})
    body["targets"] = [one.key for one in good]
    if not good:
        body["lanes"] = _views(governor)
        body["state"] = "no_targets"
        return body
    # LED-4 before the catalog: a crashed write is settled whatever the catalog
    # answers, so the two `no_roster` returns below cannot withhold it
    body["settled_writes"] = _settle_writes(governor, report)
    ok, models = _guarded("roster", lambda: list(governor.config.get("roster")
                                                or roster()))
    if not ok:
        body["models"] = []
        body["roster"] = models.as_dict()
        body["state"] = "no_roster"
        for target in good:
            body["refused"].append(
                {"target": target.key, "code": models.code,
                 "detail": "no model roster, so no start (%s)" % models.detail})
        body["lanes"] = _views(governor)
        return body
    body["models"] = list(models)
    if not body["models"]:
        # an empty live list is what the catalog answered: nothing starts, and
        # the refusal names the catalog (Q1: an empty list is not a roster)
        body["state"] = "no_roster"
        for target in good:
            body["refused"].append(
                {"target": target.key, "code": ifc.ARGUMENT_MISSING,
                 "detail": "the live catalog names no model, so no start"})
        body["lanes"] = _views(governor)
        return body
    ok, withdrawn = _guarded("asks", _withdraw_stale, governor, good, stamp)
    body["asks_withdrawn"] = withdrawn if ok else []
    if not ok:
        body["named"].append(withdrawn.as_dict())
    # 3. the bookkeeping every tick does, whatever the release or the cap says:
    #    a slot whose lease ended goes, and an intent or a dead row is settled.
    ok, orphans = _guarded("orphans", _free_orphans, governor)
    body["orphans"] = orphans if ok else orphans.as_dict()
    if not ok:
        body["named"].append(orphans.as_dict())
    ok, views = _guarded("lanes", lane_view.read, governor,
                         [one.lane for one in good])
    if not ok:
        body["named"].append(views.as_dict())
        body["state"] = "unknown"
        return body
    for lane, view in list(views.items()):
        if view.state not in (lane_view.STARTING, lane_view.GONE):
            continue
        ok, settled = _guarded("settle %s" % lane, _settle, governor, lane,
                               view, stamp, report)
        body["settled"].append(settled if ok else settled.as_dict())
    if body["settled"]:
        ok, views = _guarded("lanes", lane_view.read, governor,
                             [one.lane for one in good])
        if not ok:
            body["named"].append(views.as_dict())
            body["state"] = "unknown"
            return body
    body["lanes"] = {lane: one.as_dict() for lane, one in views.items()}
    if comparison is not None and getattr(comparison, "ok", None) is False:
        body["state"] = "stopped"
        body["why"] = "release_changed"
        return body
    decision = caps.pause(report.cap.get("reading"), at=stamp)
    body["pause"] = decision.as_dict()
    # the planner's and the council's children are execution the cap must see:
    # their markers are read once here, and a full cap starts nothing
    children = planner_children(governor)
    body["planner_children"] = children
    body["room"] = room_left(report, children)
    if decision.paused:
        body["state"] = "paused"
        return body
    active_now = hold_eval.active(governor.register())
    _page_unclaimed_conflicts(governor, report, stamp)
    ok, idle = _guarded("idle slots", _release_idle, governor, good, views)
    body["idle"] = idle if ok else idle.as_dict()
    if not ok:
        body["named"].append(idle.as_dict())
    for target in good:
        ok, red = _guarded("red_main %s" % target.key, red_main,
                           governor.store(), conn, governor.code_host,
                           repo=target.repo, base_ref=target.base_ref, at=stamp)
        # the target that read the head: the repair lane is made from it
        body["red_main"].append(dict(red if ok else red.as_dict(),
                                     target=target.key))
    cache = {"children": children}
    board = _board(governor, report, stamp)
    body["readiness"] = board
    cache["readiness"] = board
    settings = _settings(governor, report, stamp)
    body["settings"] = settings
    cache["settings"] = settings
    if board is not None and wiring.no_ready_work(board):
        # TRK-1: no ready work is BLOCKED, named, and paged once for this board;
        # the loop below still answers each target with its own reason, so no
        # ready work never becomes a silent tick and never a model loop.
        page_condition(governor, report, "readiness_no_ready_work",
                       [("status", board.get("status")),
                        ("reason", board.get("reason")),
                        ("digest", board.get("digest"))],
                       "The board has no ready work (%s%s). The governor starts "
                       "nothing and keeps no loop on it."
                       % (board.get("status"),
                          (": " + str(board.get("reason")))
                          if board.get("reason") else ""), stamp)
    for target in good:
        one = _decide(governor, target, views, active_now, stamp,
                      models=body["models"], cache=cache, report=report)
        for state in ("started", "woken", "running", "ready"):
            if one.get("state") == state:
                body[state].append(one)
                break
        else:
            if one.get("state") == "refused":
                body["refused"].append(one)
            else:
                body["no_start"].append(one)
    _repair_lanes(governor, body, active_now, stamp, cache=cache, report=report)
    if "seat" in cache and isinstance(cache["seat"], dict):
        body["seat_read"] = {"ns": cache["seat"]["ns"],
                             "lock": "read", "observed": "read"}
    elif "seat" in cache:
        body["seat_read"] = cache["seat"].as_dict()
    if body["refused"] and not (body["started"] or body["woken"]):
        body["state"] = "refused"
    elif board is not None and wiring.no_ready_work(board) \
            and not (body["started"] or body["woken"]):
        # TRK-1's word for a tick whose board offered nothing: not "ok"
        body["state"] = "blocked"
    elif not (body["started"] or body["woken"]) and _said_something(body):
        # a tick that met a failure names it, even when nothing refused: a bare
        # "ok" beside a leaked lease is the fault the lead's run found once
        body["state"] = "named"
    return body


def _page_unclaimed_conflicts(governor, report, at):
    """AUT-2 R23: a conflict on a ruling no ticket names is paged once.

    The brake reads a ticket's own ruling; a ruling that names no ticket (or is
    of another kind) is no ticket's brake, so its conflict is named here, once
    per (ruling, conflict) — never swallowed and never one page per tick.
    """
    import owner_lines
    try:
        register = governor.register()
        conflicts = list(register.conflicts(open_only=True) or ())
        if not conflicts:
            return
        rows = register.connection().execute(
            "SELECT id, text FROM rulings").fetchall()
    except Exception:                          # noqa: BLE001 - unreadable, named
        return
    named = set()
    for row in rows:
        acts = [one for one in owner_lines.acts_in_text(str(row["text"] or ""))
                if one.kind in ("SCOPE", "WITHDRAW") and one.ticket]
        if acts:
            named.add(str(row["id"]))
    for one in conflicts:
        if not isinstance(one, dict):
            continue
        ruling = str(one.get("ruling_claimed") or "")
        if ruling in named:
            continue
        page_condition(
            governor, report, "relay_conflict_unclaimed",
            [("ruling", ruling), ("conflict", str(one.get("id") or ""))],
            "Ruling %r is passed on by two relays that differ, and no ticket "
            "names it: the conflict is held and named once (AUT-2 R23)."
            % (ruling,), at)


def _said_something(body):
    """Did this tick meet a failure it had to name? (a state that is not "ok")"""
    if body.get("named"):
        return True
    for key in ("no_start", "settled"):
        for one in body.get(key) or ():
            if isinstance(one, dict) and (one.get("code")
                                          or one.get("state") in
                                          ("unresolved", "gone")):
                return True
    orphans = body.get("orphans")
    if isinstance(orphans, dict) and orphans.get("named"):
        return True
    idle = body.get("idle")
    if isinstance(idle, dict) and idle.get("named"):
        return True
    return False


def _views(governor):
    ok, views = _guarded("lanes", lane_view.read, governor)
    return {lane: one.as_dict() for lane, one in views.items()} if ok else {}


def _free_orphans(governor):
    """The slot whose lease ended, and the lease with nothing behind it (W3)."""
    conn = governor.store().connection()
    leases = governor.leases()
    held = {row["id"] for row in conn.execute(
        "SELECT id FROM leases WHERE state='held'")}
    open_leases = {str(one.get("lease_id")) for one in lane_view_intents(conn)
                   if one.get("state") == "open"}
    released_slots, released_leases, named = [], [], []
    by_lease = {}
    for slot in leases.held_slots():
        link = leases.slot_link(slot.slot_id)
        if link:
            by_lease.setdefault(link, []).append(slot)
        if not link or link not in held:
            try:
                leases.release_slot(slot.slot_id, slot.session_id)
                released_slots.append({"slot": slot.slot_id,
                                       "lease": link,
                                       "session_id": slot.session_id})
            except ifc.InterfaceRefused as exc:
                named.append({"slot": slot.slot_id, "code": exc.code})
    # a session's lease belongs to the session its row names: a wake between
    # ticks holds the lease with no slot for a moment, and that is not a leak
    # (X2). A row that is closed or missing no longer answers for a lease.
    rowed = {one["lease_id"] for one in conn.execute(
        "SELECT lease_id FROM sessions WHERE lease_id IS NOT NULL AND "
        "state IN ('active', 'idle')")}
    for row in conn.execute("SELECT * FROM leases WHERE kind='session' AND "
                            "state='held' ORDER BY rowid"):
        if row["id"] in by_lease or row["id"] in open_leases \
                or row["id"] in rowed:
            continue
        try:
            leases.release(row["id"], row["owner_id"], "no slot and no open intent")
            released_leases.append({"lease": row["id"], "scope": row["scope"]})
        except ifc.InterfaceRefused as exc:
            named.append({"lease": row["id"], "code": exc.code})
    return {"slots": released_slots, "leases": released_leases, "named": named}


def lane_view_intents(conn):
    """Every start intent's latest payload, for the orphan sweep."""
    out = []
    for row in conn.execute("SELECT entity_id FROM events WHERE "
                            "entity_type='start_intent' GROUP BY entity_id"):
        body = lane_view.intent(conn, row["entity_id"])
        if isinstance(body, dict):
            out.append(body)
    return out


def _turn_not_shown(governor, view):
    """Is this idle session's turn invisible to the host yet (K4)?

    Only an adapter that reports `last_turn_outcome` can answer; one that does
    not is not given the benefit of the doubt. N3: the doubt lasts only while
    the slot is younger than the meter's window — a session the governor never
    prompted must not hold its slot for ever.
    """
    host = getattr(governor, "host", None)
    if host is None or not view.session_id or not hasattr(host, "session"):
        return False
    try:
        record = host.session(view.session_id)
    except Exception:                      # noqa: BLE001 - unreadable is not this
        return False
    if not hasattr(record, "last_turn_outcome"):
        return False
    state = str(getattr(record, "activity", "") or "").strip().lower()
    if not (state == "idle" and getattr(record, "last_turn_outcome", None) is None):
        return False
    window = _settle_window(governor)
    if window:
        import tick as tick_module
        for slot in governor.leases().held_slots():
            if slot.slot_id == view.slot_id:
                return tick_module._slot_is_young(slot, governor.now(), window)
    return True


def _settle_window(governor):
    """The meter's own settle window, one source (`core/cap_meter.py`)."""
    meter = governor.meter() if hasattr(governor, "meter") else None
    if meter is None:
        return None
    try:
        return float(meter.config["settle_seconds"])
    except (KeyError, TypeError, ValueError):
        return None


def _release_idle(governor, good, views):
    """An idle lane keeps its slot until the tick decides it has a reason (W6).

    The decision stage frees the slot of every idle lane it does not wake, so
    this stage keeps them all and never races the wake: a slot released here
    would have to be taken again for a wake in the same tick.

    Only a lane the decision stage can actually wake is kept (N3): a quiet
    ticket starts and wakes nothing (W6), so keeping its idle session here
    would hold the slot for ever — the same leak the window ends, one stage
    earlier.
    """
    if governor.host is None or not hasattr(governor.host, "session"):
        return caps.release_idle(governor.leases(), lambda sid: None,
                                 window_seconds=_settle_window(governor),
                                 now=governor.now())
    keep = set()
    for target in good:
        state, why = reasons.quiet_ticket(governor.tracker, target.tracker_ticket)
        if why is not None or reasons.is_quiet(state, governor.tracker):
            continue
        view = lane_view.of(views, target.lane)
        if view.state == lane_view.IDLE and view.session_id:
            keep.add(view.session_id)
    return caps.release_idle(governor.leases(),
                             lambda sid: governor.host.session(sid), keep=keep,
                             window_seconds=_settle_window(governor),
                             now=governor.now())


def _decide(governor, target, views, active_holds, stamp, models=None,
            cache=None, report=None):
    """One target's decision, and the slot of an idle lane it does not wake."""
    view = lane_view.of(views, target.lane)
    one = _one_target(governor, target, views, active_holds, stamp,
                      models=models, cache=cache if cache is not None else {},
                      report=report)
    if view.state == lane_view.IDLE and one.get("state") != "woken"             and view.slot_id:
        if _turn_not_shown(governor, view):
            # K4: its turn is not shown yet, so it is running and the slot is
            # the meter's (N1) — not idle's to give back
            one["slot_released"] = False
            one["slot_kept"] = "its turn is not shown yet"
        else:
            ok, released = _guarded("release idle slot %s" % target.lane,
                                    governor.leases().release_slot,
                                    view.slot_id, view.session_id)
            one["slot_released"] = bool(ok)
            if not ok:
                one["slot_code"] = released.code
    return one


# -- the planner's children, as lanes ------------------------------------
#: Where the planner keeps a ticket's child marker (`planner.marker`).
PLANNER_DIR = "planner"
#: The phases in which a child is a lane: it is running and holds a slot's worth
#: of the cap. `done` (or anything else) is not.
CHILD_PHASES = ("draft", "council")


def room_left(report, children):
    """The slots a start could still take, beside the live children (None: no cap).

    A cap that is paused or refused has no room by definition; one that names no
    capacity is not judged (None), so a governor without a cap is never blocked
    by a term nobody set. The lanes this tick already started are spent: the
    cap's figure is the tick's own reading, taken before the first start, so a
    second start must not read it as though nothing had started.
    """
    cap = (getattr(report, "cap", None) or {})
    if cap.get("state") == "refused":
        return 0
    decision = cap.get("decision") if isinstance(cap.get("decision"), dict) else cap
    if decision.get("paused") or cap.get("state") == "paused":
        return 0
    terms = decision.get("terms") or {}
    left = terms.get("capacity_left")
    if left is None:
        return None
    known = children if isinstance(children, list) else []
    started = (getattr(report, "dispatch", None) or {}).get("started") or []
    return int(left) - len(known) - len(started)


def planner_children(governor):
    """The live planner/council children, read from their markers.

    PLN-2's planner and its council run as children of the governor
    (`planner.marker`), and a child is execution the cap must see: a lane's worth
    of the machine and of the provider. The marker names the phase and the process
    (pid plus creation time, 4.3a); a child whose phase is `draft` or `council`
    and whose process is alive is one lane. The reading is a read: nothing is
    written, no marker is created, and an unreadable marker is not a lane.
    """
    import json
    import os as os_module
    root = os_module.path.join(getattr(governor, "state", "") or "",
                               PLANNER_DIR)
    if not root or not os_module.path.isdir(root):
        return []
    out = []
    for ticket in sorted(os_module.listdir(root)):
        path = os_module.path.join(root, ticket, "child.json")
        try:
            with open(path, encoding="utf-8") as stream:
                body = json.load(stream)
        except (OSError, ValueError):
            continue
        if not isinstance(body, dict) or body.get("phase") not in CHILD_PHASES:
            continue
        pid = body.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            continue
        created = body.get("created")
        identity = ifc.ProcessIdentity(pid, str(created) if created else None)
        liveness = "known"
        try:
            import stop as stop_module
            alive = stop_module.alive(identity)
        except Exception:                      # noqa: BLE001 - unreadable is not dead
            alive = True
        if created is None:
            # a stated None is not "alive for ever": the process's creation time
            # cannot be compared, so the child is counted (a slot is never given
            # away on doubt) and named as unknown
            liveness = "unknown"
        elif not alive:
            continue
        out.append({"ticket": ticket, "pid": pid,
                    "created": None if created is None else str(created),
                    "phase": body.get("phase"), "liveness": liveness})
    return out


# -- one target's decision -------------------------------------------------
def _board(governor, report, at):
    """The tick's one readiness answer (TRK-1); None when no project is wired.

    It is taken once per tick, before any target decides, and its failure is
    named: a board the governor could not read starts nothing, and the reason is
    that failure — never "ok".
    """
    ok, board = _guarded("readiness", wiring.readiness_verdict, governor, at)
    if ok:
        return board
    body = {"status": "BLOCKED", "reason": "readiness_unreadable",
            "code": board.code, "detail": board.detail[:400], "ready": [],
            "blocked": [], "digest": None}
    if report is not None:
        report.named.append(dict(body, call=board.call))
    return body


def _settings(governor, report, at):
    """The tick's one settings answer (CFG-2), read when its interval is due."""
    ok, settings = _guarded("settings", wiring.settings_verdict, governor, at)
    if ok:
        return settings
    body = {"state": "refused", "code": settings.code,
            "detail": settings.detail[:400]}
    if report is not None:
        report.named.append(dict(body, call=settings.call))
    return body


def _settle_writes(governor, report):
    """Every open remote-write intent looked up, oldest first, bounded (LED-4)."""
    ok, swept = _guarded("settle", wiring.settle_writes, governor)
    if ok:
        return swept
    body = {"state": "refused", "code": swept.code,
            "detail": swept.detail[:400]}
    if report is not None:
        report.named.append(dict(body, call=swept.call))
    return body


def _one_target(governor, target, views, active_holds, stamp, models=None,
                cache=None, report=None):
    """One target end to end, from the lane view; every fault is that target's."""
    conn = governor.store().connection()
    view = lane_view.of(views, target.lane)
    if view.state in (lane_view.UNKNOWN,):
        return {"target": target.key, "state": "unknown", "lane": target.lane,
                "detail": view.detail or "the lane cannot be read, so nothing "
                                        "is started or freed"}
    if view.state == lane_view.ENDED:
        return {"target": target.key, "state": "ended", "lane": target.lane,
                "detail": "the session-end pair closed this lane; it is never "
                          "woken or started again under the same attempt (W5)"}
    if wiring.project_of(governor) is None:
        # the checks that gate a start have no input, so this target is not
        # dispatched to: an unguarded start is refused, and named
        page_condition(governor, report, wiring.PROJECT_MISSING,
                       [("target", target.key)],
                       "No project config is named for %r, so the readiness and "
                       "plan checks cannot be read. Nothing is dispatched to it "
                       "until the configuration names one." % target.key, stamp)
        return {"target": target.key, "state": "refused",
                "code": wiring.PROJECT_MISSING,
                "detail": "the configuration names no project (CFG-1), so the "
                          "checks that gate a start cannot be read; the target "
                          "is refused rather than run unguarded"}
    # PLN-5: the plan changed after this run started. The run is PAUSED until
    # the owner accepts the plan the home holds now, so nothing is started and
    # nothing is woken here -- the pause is a stopped lane, not a ledger row.
    import plan_pause
    stopped = plan_pause.paused(governor, target)
    if stopped is not None:
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "code": "plan_paused", "plan_pause": stopped,
                "detail": "the plan changed after this run started (%s); the run "
                          "is PAUSED until the owner accepts the plan the home "
                          "holds now (PLN-5)" % ", ".join(
                              stopped.get("reasons") or ("plan_removed",))}
    # W6: the ticket's own state decides before anything else starts
    state, why = reasons.quiet_ticket(governor.tracker, target.tracker_ticket)
    if why is not None:
        page_condition(governor, report, "ticket_unreadable",
                        [("ticket", target.tracker_ticket), ("why", why)],
                        "The governor cannot read the lane's ticket, so it "
                        "starts nothing there.", stamp)
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "code": why, "detail": "the ticket cannot be read, so nothing "
                                       "starts (W6)"}
    if reasons.is_quiet(state, governor.tracker):
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "detail": "the ticket is %s, so nothing starts and nothing "
                          "wakes (W6)" % state}
    # STO-4/R11: an open incident keeps its lane blocked until the owner closes
    # it — before a start and before a wake, with the gate's own word. The page
    # is the incident's own (one, from the tick's incident step), never a second.
    try:
        import outbound_gate
        blocked = outbound_gate.lane_refusal(conn, target.lane,
                                             op="decide", target=target.key)
    except Exception as exc:                   # noqa: BLE001 - unreadable is blocked
        blocked = {"code": outbound_gate.LANE_BLOCKED,
                   "detail": "the incident reading failed: %s: %s"
                             % (type(exc).__name__, str(exc)[:200])}
    if isinstance(blocked, dict):
        return {"target": target.key, "state": "refused",
                "lane": target.lane, "code": blocked["code"],
                "detail": blocked["detail"]}
    if blocked is not None:
        return {"target": target.key, "state": "refused",
                "lane": target.lane, "code": blocked.code,
                "incident_ids": list(getattr(blocked, "incident_ids", ()) or ()),
                "detail": str(blocked)}
    verdict = preflight_verdict(conn, target.key)
    if verdict is not None and verdict.get("verdict") not in (None, "passed"):
        return {"target": target.key, "state": "refused",
                "code": ifc.POLICY_REFUSED,
                "detail": "a preflight refusal is recorded: %s"
                          % (verdict.get("detail") or verdict.get("verdict"))}
    refused = wiring.settings_gate(governor, (cache or {}).get("settings"))
    if refused is not None:
        # CFG-2: a mandatory setting that is absent, unreadable, unknown or
        # drifted refuses the dispatch, naming it (the governor reads them)
        return dict(refused, target=target.key, lane=target.lane)
    held = hold_eval.gating(active_holds, lane=target.lane,
                            ticket=target.tracker_ticket, action="dispatch")
    if held is not None:
        # the owner's hold wakes nothing either: a due watch is spent and named
        ok, spent = _guarded("watches %s" % target.lane,
                             reasons.spend_due_watches, governor, target.lane,
                             view.session_id, stamp)
        one = {"target": target.key, "state": "ready", "lane": target.lane,
               "gated_by": getattr(held, "hold_id", None),
               "spent_watches": spent if ok else []}
        if not ok:
            one["spent_detail"] = getattr(spent, "detail", None)
        return one
    if view.state == lane_view.RUNNING:
        stalled = _missed_progress(governor, target, view, stamp, report)
        one = {"target": target.key, "state": "running", "lane": target.lane,
               "session_id": view.session_id, "detail": "the turn is running"}
        if stalled is not None:
            one["missed_progress"] = stalled
        return one
    if view.state not in (lane_view.NONE, lane_view.IDLE):
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "detail": "the lane is %s, so nothing starts" % view.state}
    refused = standing_rules.refuse(governor, target)
    if refused is not None:
        return refused
    # TRK-1: the board's own word for this ticket, asked before a start or a
    # wake — a running lane is described as running above, never as "blocked"
    verdict = wiring.target_verdict(governor, target,
                                    (cache or {}).get("readiness"))
    if verdict is not None:
        return verdict
    # AUT-3/AUT-4: the owner's scope ruling, an unwritten directive on the
    # ticket, an untracked "Go" and the scope text the G0 pin approved are
    # asked once here -- after the board has said the ticket may start, before
    # a slot is taken; each refusal is named and paged once
    ok, scope = _guarded("scope %s" % target.key, scope_gate.check, governor,
                         target, report=report, at=stamp, cache=cache)
    if not ok:
        # READ7-B: a gate that could not answer this tick is not a cure for what
        # it paged at the last tick -- its conditions stay open
        import pages as pages_module
        for one in pages_module.open_conditions(
                governor.store().connection(), part=("target", target.key)):
            if report is not None and one["entity"] \
                    not in report.conditions_blind:
                report.conditions_blind.append(one["entity"])
        return {"target": target.key, "state": "refused", "code": scope.code,
                "detail": "the scope gate could not answer: %s" % scope.detail}
    if scope is not None:
        return scope
    # a start is due, if the cap has room for one: a live planner or council
    # child is a lane, and the last slot it holds starts nothing here
    room = room_left(report, cache.get("children") if cache else None)
    if room is not None and room <= 0:
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "code": "cap_full",
                "detail": "the cap has no room for another lane (%s)"
                          % (report.cap.get("state"),)}
    # the seat is asked, and the lock and the readings are read once (Y1)
    inputs = seat_inputs(governor, cache if cache is not None else {})
    if isinstance(inputs, Failure):
        return {"target": target.key, "state": "refused", "code": inputs.code,
                "detail": inputs.detail}
    ok, seat = _guarded("seats %s" % target.key, _seat, governor, target,
                        models=models, lock=inputs["lock"],
                        observed=inputs["observed"])
    if not ok:
        return {"target": target.key, "state": "refused", "code": seat.code,
                "detail": "the seat preflight failed: %s" % seat.detail}
    ok, plan = _guarded("plan %s" % target.key, _plan, governor, target)
    if not ok:
        return {"target": target.key, "state": "refused", "code": plan.code,
                "detail": "the plan gate failed: %s" % plan.detail}
    # AUT-4#2 (R11, 5.1 #24): the paths the item's accepted plan declares, asked
    # here -- after the cheap gates above (the lane view, the cap, holds, the
    # seat) and on the plan gate's own read, so an item that cannot start costs
    # no read of the plan home and a plan home is read once per item per tick
    ok, declared = _guarded("declared %s" % target.key,
                            scope_gate.check_declared, governor, target, plan,
                            report=report, at=stamp)
    if not ok:
        # READ7-B: a gate that could not answer this tick is not a cure for what
        # it paged at the last tick -- its conditions stay open
        import pages as pages_module
        for one in pages_module.open_conditions(
                governor.store().connection(), part=("target", target.key)):
            if report is not None and one["entity"] \
                    not in report.conditions_blind:
                report.conditions_blind.append(one["entity"])
        return {"target": target.key, "state": "refused", "code": declared.code,
                "detail": "the scope gate could not answer: %s"
                          % declared.detail}
    if declared is not None:
        return declared
    ok, _round = _guarded("council %s" % target.key, _council_round, governor,
                          target, plan)
    if not ok:
        return {"target": target.key, "state": "refused",
                "code": _round.code,
                "detail": "the council gate failed: %s" % _round.detail}
    ok, checked = _guarded("preflight %s" % target.key,
                           targets_module.require_dispatchable, target,
                           preflight=seat)
    if not ok:
        return {"target": target.key, "state": "refused", "code": checked.code,
                "detail": checked.detail}
    model = None
    if models:
        if not isinstance(seat, dict) or not seat.get("model"):
            return {"target": target.key, "state": "refused",
                    "code": ifc.ARGUMENT_MISSING,
                    "detail": "no model recorded for the seat, so no start"}
        model = seat["model"]
        if model not in models:
            return {"target": target.key, "state": "refused",
                    "code": ifc.POLICY_REFUSED,
                    "detail": "the seat names %r, which is not in the roster"
                              % (model,)}
    if view.state == lane_view.IDLE:
        return _wake_with_reason(governor, target, view, stamp, model=model,
                                 plan=plan.get("digest"))
    import upkeep
    standing = hold_eval.gating(active_holds, action=upkeep.STOP_ACTION)
    if standing is not None:
        # GOV-4 (#4): a hold that covers the stop covers a START — no session is
        # created and no first prompt is sent, and the target is named as held.
        # A wake asks the same two facts in `_stop_now`, before it sends (A).
        why = ("the hold %s on the stop action still stands, so no session is "
               "created and no first prompt is sent"
               % (getattr(standing, "hold_id", ""),))
        return {"target": target.key, "state": "held", "lane": target.lane,
                "why": why, "code": ifc.POLICY_REFUSED, "detail": why}
    return _start_new(governor, target, stamp, model=model,
                      plan=plan.get("digest"))


def _prepared(governor):
    """The checkout the start places lanes from, read by name (STO-1).

    The key is read here, in the dispatcher, so `tick.CONFIG_OPTIONAL`'s entry
    and its reader are the same list (J4); `lane_workspace` validates the path.
    """
    return governor.config.get("repo_checkout")


def _order_check(governor, target, plan=None):
    """The lane's order, checked before anything is taken (`gov/lane_order.py`)."""
    import lane_order
    return lane_order.check(governor, target, plan)


def _record_host(governor, lease_id):
    """The host the lane runs in, written on its lease with its creation time.

    GOV-4/R24: the tree's root is a process id **and** its creation time. The
    governor starts no process for a host lane (SES-1), so the one process it
    can name is the host instance the lane's turns run in; `upkeep.started`
    keeps `host` out of the killer's list, because the governor never kills the
    host — the lane's stop is its cancel and a read-back.
    """
    instance = getattr(getattr(governor, "host", None), "instance", None)
    pid = getattr(instance, "pid", None)
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    created = ifc.process_creation_time(pid)
    if created is None:
        return None
    try:
        governor.leases().add_process(
            lease_id, ifc.ProcessIdentity(pid, created), role="host")
    except ifc.InterfaceRefused as exc:
        return {"state": "refused", "code": exc.code,
                "detail": (exc.detail or "")[:200]}
    return {"state": "written", "pid": pid, "created_at": created,
            "role": "host"}


def _close_session(governor, sid):
    """Close a session the start just made (the host's own call), named."""
    if sid is None or governor.host is None \
            or not hasattr(governor.host, "close"):
        return None
    ok, closed = _guarded("close %s" % sid, governor.host.close, sid)
    if not ok:
        return {"state": "unknown", "code": closed.code,
                "detail": closed.detail}
    return {"state": getattr(closed, "state", None),
            "code": getattr(closed, "code", None),
            "detail": getattr(closed, "detail", ""),
            "cancelled": (getattr(closed, "data", None) or {}).get("cancel")}


def _give_back(governor, lane, sid, lease, slot_key, at=None):
    """A refused start's session, folder, slot and lease -- each named.

    The session first: a live session whose start was refused must not outlive
    the refusal. The folder goes only when it is empty (`lane_workspace.abandon`
    refuses one that holds work), and the slot and the lease go with it.
    """
    closed = _close_session(governor, sid)
    ok, back = _guarded("abandon %s" % lane, lane_workspace.abandon, governor,
                        lane, at)
    dropped = _drop_lease(governor, lease, slot_key, lane)
    return {"session": closed,
            "workspace": back if ok else {"state": "refused",
                                          "code": back.code,
                                          "detail": back.detail},
            "dropped": dropped}


def _start_new(governor, target, stamp, model=None, plan=None):
    """A start: its order, its folder, one lease, its slot, the intent, the bind.

    The order is checked first (`gov/lane_order.py`), then the folder is known to
    exist as a place (the config's `repo_checkout`); both refusals cost no
    session, no slot and no lease. A refusal after the bind -- the host shows
    another folder, the order refuses once written -- closes the session it just
    created, gives the folder, the slot and the lease back, and is the row.
    """
    ok, checked = _guarded("order %s" % target.key, _order_check, governor,
                           target, plan)
    if not ok:
        return {"target": target.key, "state": "refused",
                "code": checked.code,
                "detail": "the lane's order was refused: %s"
                          % (checked.detail,)}
    clone = _prepared(governor)
    if not lane_workspace.placed(governor, clone=clone):
        return {"target": target.key, "state": "refused",
                "code": ORDER_NO_FOLDER,
                "detail": "the governor names no `repo_checkout`, so the lane "
                          "has no working folder of its own; no start without one"}
    ok, made = _guarded("start %s" % target.key, _lease, governor, stamp,
                        target.lane)
    if not ok:
        return {"target": target.key, "state": "refused", "code": made.code,
                "detail": str(made.detail)[:400]}
    slot_key, lease = made
    workspace = None
    ok, prepared = _guarded("workspace %s" % target.key,
                            lane_workspace.prepare, governor, target,
                            lease.lease_id, stamp, clone)
    if not ok:
        dropped = _drop_lease(governor, lease, slot_key, target.lane)
        return {"target": target.key, "state": "refused",
                "code": prepared.code,
                "detail": "the lane's folder was refused: %s"
                          % (prepared.detail,), "dropped": dropped}
    workspace = prepared
    ok, _intent_body = _guarded("intent %s" % target.key, _record_intent,
                               governor, target.lane, lease.lease_id, slot_key,
                               "open", stamp)
    if not ok:
        back = _give_back(governor, target.lane, None, lease, slot_key, stamp)
        return {"target": target.key, "state": "refused",
                "code": _intent_body.code,
                "detail": "the intent was not recorded (%s); everything went "
                          "back: %r" % (_intent_body.detail, back)}
    ok, binding = _guarded(
        "bind %s" % target.key, governor.host.bind, target.lane,
        lease.lease_id, slot_key, model=model,
        workspace_root=workspace["path"] if workspace else None)
    if not ok and binding.origin in ("release", "release_slot"):
        # the create was answered plainly and only its clean-up failed: the
        # start did not happen, so the intent closes and everything goes back
        _record_intent(governor, target.lane, lease.lease_id, slot_key,
                       "not_landed", stamp)
        back = _give_back(governor, target.lane, None, lease, slot_key, stamp)
        return {"target": target.key, "state": "refused", "code": binding.code,
                "detail": "the start did not land and its clean-up was refused: "
                          "%s" % binding.detail, "back": back}
    if not ok:
        # a create whose reply never came back is unknown, never "not done"
        # (S7a-A's outcome rule): the intent, the slot and the lease all stay and
        # the next tick settles them by this lease id, so nothing is created
        # twice. The adapter's own `not_done` is the only word that frees them.
        return {"target": target.key, "state": "unresolved",
                "code": binding.code,
                "detail": "the start did not answer: %s" % binding.detail,
                "lease_id": lease.lease_id, "slot_key": slot_key}
    if workspace is not None and getattr(binding, "state", None) == "done":
        ok, shown = _guarded("confirm %s" % target.key, lane_workspace.confirm,
                             governor.host, binding.session_id,
                             workspace["path"])
        if not ok:
            _record_intent(governor, target.lane, lease.lease_id, slot_key,
                           "not_landed", stamp,
                           session_id=getattr(binding, "session_id", None))
            back = _give_back(governor, target.lane,
                              getattr(binding, "session_id", None), lease,
                              slot_key, stamp)
            return {"target": target.key, "state": "refused",
                    "code": shown.code,
                    "detail": "the host did not confirm the folder: %s"
                              % (shown.detail,),
                    "session_id": getattr(binding, "session_id", None),
                    "back": back}
    return _bound(governor, target, binding, lease.lease_id, slot_key, stamp,
                  plan=plan, model=model, workspace=workspace)


def _bound(governor, target, binding, lease_id, slot_key, stamp, plan=None,
           model=None, workspace=None):
    """The rest of a start whose create the host answered yes to."""
    state = getattr(binding, "state", None) or (
        "done" if getattr(binding, "done", False) else "unknown")
    if state != "done":
        if state == "not_done":
            _record_intent(governor, target.lane, lease_id, slot_key,
                           "not_landed", stamp)
            dropped = _drop_lease(governor, _Lease(lease_id), slot_key,
                                  target.lane)
            return {"target": target.key, "state": "refused",
                    "code": binding.code or ifc.ADAPTER_UNKNOWN,
                    "detail": binding.detail, "dropped": dropped}
        # unknown: the intent, the slot and the lease all stay (S7a-A's seam)
        return {"target": target.key, "state": "unresolved",
                "code": binding.code or ifc.ADAPTER_UNKNOWN,
                "detail": binding.detail, "slot": binding.slot_id,
                "slot_key": binding.slot_key or slot_key}
    ok, renamed = _guarded("rename %s" % target.key, caps.rename_slot,
                           governor.leases(), binding.slot_id,
                           binding.slot_key or slot_key, binding.session_id)
    if not ok:
        return {"target": target.key, "state": "unresolved", "code": renamed.code,
                "detail": "the slot was not renamed: %s" % renamed.detail,
                "session_id": binding.session_id}
    _record_intent(governor, target.lane, lease_id,
                   binding.slot_key or slot_key, "bound", stamp,
                   session_id=binding.session_id)
    # GOV-4: the tree's root is written on the lane's lease — the host the
    # lane's turns run in, with its creation time (R24); the stop never ends it
    host_row = _record_host(governor, lease_id)
    ok, bound = _guarded("bind_run %s" % target.key, _bind_run, governor,
                         binding, target, plan=plan, at=stamp)
    if plan:
        # PLN-5's reference: the run's own event carries the digest it started
        # on, in the same unit as the run's creation (S-PLN-C's seam file).
        run_id = (bound or {}).get("run_id") if isinstance(bound, dict) else None
        _guarded("run_plan %s" % target.key, _record_run_plan, governor,
                 run_id, target, plan, stamp)
    ok, minted = _guarded("mint %s" % target.key, _mint_for_start, governor,
                         target, plan, lease_id,
                         (bound or {}).get("run_id")
                         if isinstance(bound, dict) else None, at=stamp)
    read_back = _model_read_back(governor, binding.session_id, model)
    sent = _first_prompt(governor, target.lane, binding.session_id, stamp)
    if isinstance(sent, dict) and sent.get("state") == "refused" \
            and str(sent.get("code") or "").startswith("order_"):
        # the order refused after the bind: this session never gets a start, so
        # it is closed, the folder, the slot and the lease go back, and the row
        # is the refusal with the order's own code
        _record_intent(governor, target.lane, lease_id, slot_key, "not_landed",
                       stamp, session_id=binding.session_id)
        back = _give_back(governor, target.lane, binding.session_id,
                          _Lease(lease_id), slot_key, stamp)
        return {"target": target.key, "state": "refused",
                "code": sent["code"],
                "detail": "the lane's order was refused after the bind: %s"
                          % (sent.get("detail"),),
                "session_id": binding.session_id, "back": back,
                "prompt": sent}
    one = {"target": target.key, "state": "started", "plan": plan,
           "run": bound if ok else bound.as_dict(),
           "lane": target.lane, "session_id": binding.session_id,
           "slot": binding.slot_id, "renamed": renamed["renamed"],
           "name": binding.read_back, "model": model,
           "workspace": workspace, "host_process": host_row,
           "assignment": minted if ok else None,
           "assignment_error": None if ok else minted.code,
           "model_read_back": read_back, "prompt": sent}
    if isinstance(read_back, dict) and read_back.get("state") == "other":
        one["model_mismatch"] = True
    return one


def _mint_for_start(governor, target, plan, lease_id, run_id, at=None):
    """PLN-4: the assignment the run is bounded by, written where the runner reads it.

    The assignment names the lane's own folder and branch (STO-1): the folder
    when the governor places lanes, the branch always (`step/<lane>`).
    """
    import mint
    folder = lane_workspace.folder_of(governor, target.lane)
    worktree = folder["path"] if lane_workspace.placed(
        governor, clone=_prepared(governor)) else str(target.repo)
    return mint.mint_for_start(governor, target, plan, lease_id, run_id,
                               branch=folder["branch"],
                               worktree=worktree, at=at)


def _record_run_plan(governor, run_id, target, plan, at=None):
    """The run's start event names its plan digest (S-PLN-C's seam, PLN-5)."""
    if not run_id:
        return None
    return wiring.record_start_plan(governor, run_id, target.tracker_ticket,
                                    plan, at)


def _model_read_back(governor, sid, model):
    """W12: read the created session's model back against the roster's answer.

    The host's description carries no model on a session (S3's receipt), so the
    answer is `not_named` when it names none — the row stays the authority — and
    a name that differs is `other`, which the start says out loud.
    """
    if not model or sid is None or governor.host is None:
        return None
    ok, record = _guarded("read back %s" % sid, governor.host.session, sid)
    if not ok:
        return {"state": "unknown", "code": record.code, "detail": record.detail}
    named = getattr(record, "model", None)
    if named is None:
        named = (getattr(record, "metadata", None) or {}).get("model")
    if named is None:
        return {"state": "not_named", "model": None,
                "detail": "the host names no model on a session"}
    return {"state": "same" if named == model else "other", "model": named}


def first_prompt_id(sid):
    """The start's own prompt id for a session: one id per session, for ever.

    It is derived from the session itself and not from the lease, so a lane
    adopted after a lost reply, or prompted again after a crash, carries the
    same id: the host answers 40927 for it and the text is never sent twice.
    """
    return prompt_id_for("start-%s" % str(sid))


def _first_prompt(governor, lane, sid, at=None):
    """The start's own prompt: the lane's order, once, with its digest kept.

    The text is `gov/lane_order.py`'s: the ticket, the published plan and the
    file holding its full text, the folder and branch, the assignment and the
    command that verifies it, the tests, the spool, the rules. A fact the order
    needs and the governor cannot read refuses the prompt, naming it — and an
    order already written is sent again byte for byte, so a crash between the
    start and this prompt sends the same text under the same id.
    """
    if sid is None or governor.host is None:
        return None
    import lane_order
    prompt_id = first_prompt_id(sid)
    target = _target_for_lane(governor, lane)
    if target is None:
        return {"state": "refused", "code": "order_no_target",
                "detail": "no target names the lane %r" % (lane,)}
    # the ledger as the order is put together (r2): a directive or a plan that
    # lands after this read is news for the next tick, not part of an order that
    # did not name it
    order_seq = reasons._ledger_seq(governor.store().connection())
    try:
        order = lane_order.stored(governor.config, target.tracker_ticket,
                                  sid=sid) \
            or lane_order.text(governor, target, sid=sid)
    except lane_order.LaneOrderRefused as exc:
        return {"state": "refused", "code": exc.code, "detail": exc.detail}
    # LED-6: the governor's own prompt stands in its record **before** the send,
    # so a steer that arrives mid-turn finds the prompt it answers and a lost
    # reply leaves the row the retry will use (the id is the prompt's identity).
    note = _note_prompt(governor, lane, sid, prompt_id, "start", at,
                        order_digest=order["digest"],
                        order_file=order["file"], text=order["text"],
                        order_seq=order_seq)
    ok, sent = _guarded("prompt %s" % sid, governor.host.prompt, sid,
                        order["text"], prompt_id)
    if not ok:
        return {"state": "refused", "code": sent.code, "detail": sent.detail}
    state = getattr(sent, "state", "unknown")
    if state == "done":
        _note_sent(governor, lane, note, at)
    return {"state": state, "prompt_id": prompt_id,
            "order_digest": order["digest"], "order_file": order["file"],
            "detail": getattr(sent, "detail", "")}


def _target_for_lane(governor, lane):
    """The target document that names this lane, as the tick reads them."""
    for document in getattr(governor, "targets", ()) or ():
        try:
            one = targets_module.read(document)
        except targets_module.TargetRefused:
            continue
        if str(one.lane) == str(lane):
            return one
    return None


def prompt_events(conn, sid):
    """LED-6: the prompts the governor recorded for one session, by prompt id.

    `_note_prompt` writes each prompt into `control.db` **before** its send, and
    that record — never the session's own `trace.db` — is what the count asks.
    One entry per prompt id, from its **first** event: the attempt is the send,
    and a later settlement never moves its time, so a message with that id and
    text after the first attempt is the governor's (R20). A prompt event that
    names no text hash of the SHA-256 form attributes nothing and is named
    (R24); the log's reading of a message never stands in for it — the log is
    the agent's too.
    """
    out, unhashed = {}, []
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='prompt' ORDER BY seq"):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or str(body.get("sid")) != str(sid):
            continue
        prompt_id = str(body.get("prompt_id") or "")
        if not prompt_id:
            continue
        digest = body.get("text_sha256")
        if not isinstance(digest, str) or not SHA256.match(digest):
            if prompt_id not in unhashed:
                unhashed.append(prompt_id)
            continue
        if prompt_id in out:
            continue                       # the first attempt's time stands
        out[prompt_id] = {"prompt_id": prompt_id, "text_sha256": str(digest),
                          "at": body.get("at"), "kind": body.get("kind")}
    return out, sorted(one for one in unhashed if one not in out)


def note_prompts_into(trace, conn, sid):
    """LED-6: the governor's own prompts, copied into the session's trace store.

    `trace.db` is the agent's; it can never be the source for what the governor
    sent. The source is `control.db`: `_note_prompt` writes each prompt there
    **before** its send, and the trace store's rows are made its output at the
    close, before `owner_input.capture` counts. A row the record does not name is
    foreign and removed, and a row that contradicts it is overwritten — both are
    named in the answer, and neither refuses the close (R20/R24). A prompt event
    that names no text hash is not copied: it attributes nothing, and it is
    named. A prompt whose recorded time cannot be read is named too, never
    written with a time of its own.
    Returns the names, and the record's own rows for the count to ask.
    """
    import host_log
    import owner_input
    found, unhashed = prompt_events(conn, sid)
    rows, skipped = [], []
    for prompt_id, one in sorted(found.items()):
        if host_log.parse_time(one.get("at")) is None:
            skipped.append(prompt_id)
            continue
        rows.append({"prompt_id": prompt_id,
                     "text_hash": one["text_sha256"], "at": one.get("at"),
                     "kind": "steer" if str(one.get("kind")) == "steer"
                             else "prompt"})
    copied = owner_input.sync_prompts(trace, sid, rows)
    copied["skipped"] = skipped
    copied["unhashed"] = unhashed
    copied["prompts"] = {one["prompt_id"]: {"text_sha256": one["text_hash"],
                                            "at": one["at"]}
                         for one in rows}
    return copied


def lane_of(governor, sid):
    """The lane a session's own row names — a child's key, a parent's lane.

    A prompt's record names the lane it was sent to; a session's row is where that
    lane stands (`child_sessions` gives every child its own key).
    """
    row = governor.store().connection().execute(
        "SELECT lane FROM sessions WHERE sid=?", (str(sid),)).fetchone()
    lane = row["lane"] if row is not None else None
    return lane if isinstance(lane, str) else ""


def touched(governor, sid, prompt_id, kind, text, send, at=None):
    """One prompt to a session: recorded before the send, marked sent after it.

    `send` is the host call (`host.prompt`); the record is `_note_prompt`'s and
    `_note_sent`'s, the same functions a lane's start and wake use (G-6). The
    time is the governor's own clock — the tick's — never the wall clock behind
    its back, and a caller that holds the tick's stamp passes it.
    """
    lane = lane_of(governor, sid)
    note = _note_prompt(governor, lane, sid, prompt_id, kind,
                        at if at is not None else governor.now(), text=text)
    ok, sent = _guarded("prompt %s" % sid, send, sid, text, prompt_id)
    if not ok:
        return False, sent
    if getattr(sent, "state", "unknown") == "done":
        _note_sent(governor, lane, note, at)
    return True, sent


def _note_prompt(governor, lane, sid, prompt_id, kind, at=None, *,
                 order_digest=None, order_file=None, text=None, order_seq=None):
    """One prompt, recorded before the send: it says **about to send**.

    A start's note carries the order's own digest and file, so the text a lane
    was sent is named by what it hashed to, not by when it was sent. The note is
    not a send: `_note_sent` is its other half, and only that one makes the lane
    prompted (G-4). `order_seq` is the ledger as the order was put together:
    input written after it is news for a later tick (r2).
    """
    conn = governor.store().connection()
    body = {"sid": sid, "prompt_id": prompt_id, "kind": kind,
            "at": clock.now(at), "state": "about_to_send"}
    if order_digest:
        body["order_digest"] = order_digest
    if order_file:
        body["order_file"] = str(order_file)
    if order_seq is not None:
        body["order_seq"] = int(order_seq)
    if text is not None:
        import owner_input
        body["text_sha256"] = owner_input.text_hash(str(text))
    revision = governor.store().current_revision(conn, "prompt", lane)
    try:
        governor.store().append(conn, ifc.Event(
            event_id="prompt:%s:%s" % (lane, prompt_id), kind="note",
            entity_type="prompt", entity_id=lane, at=clock.now(at),
            payload=body), revision)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise
    return body


def _first_note(governor, lane, prompt_id):
    """The prompt's own first record: the attempt, and the time it was made."""
    conn = governor.store().connection()
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='prompt' AND entity_id=? "
                            "ORDER BY seq", (lane,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) \
                and str(body.get("prompt_id")) == str(prompt_id):
            return body
    return None


def _note_sent(governor, lane, note, at=None):
    """The note's other half: the host answered that the prompt was taken.

    The **first** record's row — its hash, its kind, and the time of the first
    attempt — with `state` **sent**; a settlement on a later tick never moves
    the time forward (T-4). What `prompted` reads and what the close copies.
    """
    first = _first_note(governor, lane, note["prompt_id"]) or note
    body = dict(first, state="sent")
    conn = governor.store().connection()
    revision = governor.store().current_revision(conn, "prompt", lane)
    try:
        governor.store().append(conn, ifc.Event(
            event_id="prompt:%s:%s:sent" % (lane, body["prompt_id"]),
            kind="note", entity_type="prompt", entity_id=lane,
            at=clock.now(at), payload=body), revision)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise
    return body


def prompted(conn, lane, sid):
    """Has this session of this lane been **sent** a prompt? (X1, G-4)

    The note written before a send is not one: a prompt whose send failed or
    never answered is owed again, by the same id.
    """
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='prompt' AND entity_id=?", (lane,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("sid") == sid \
                and body.get("state") == "sent":
            return True
    return False


def first_reason(governor, lane, sid, at=None):
    """A lane that has never been prompted owes its first prompt (X1)."""
    conn = governor.store().connection()
    if prompted(conn, lane, sid):
        return None
    reasons.record(governor.store(), conn, lane, "new_input",
                   "first:%s" % sid,
                   "The lane has not been told why it exists yet.",
                   at=at, detail="the first prompt",
                   prompt_id=first_prompt_id(sid))
    return "first:%s" % sid


def _stop_now(governor, sid):
    """`(points, why)`: this lane's stop episodes, and why nothing may be sent now.

    Two facts about **now**, never the newest stop row (GOV-4, A):

    * does a standing hold of the register cover this lane's stop — whatever
      other stop rows exist? Then nothing is sent and nothing consumed;
    * is a **cancel** episode that names this session still open (neither
      closed nor given up)? Then nothing is sent and nothing consumed either,
      and what the owner writes meanwhile waits and goes out once after it.

    `points` is every episode that named the session, each with its own newest
    row and its own beginning (`gov/upkeep.py::episodes`); what a cancel settles
    is asked of them by `gov/upkeep.py::drop_settled`.
    """
    import hold_eval
    import upkeep
    points = upkeep.episodes(governor, sid)
    standing = hold_eval.gating(hold_eval.active(governor.register()),
                                action=upkeep.STOP_ACTION)
    if standing is not None:
        return points, ("the hold %s on the stop action still stands, so "
                        "nothing is sent to this lane"
                        % (getattr(standing, "hold_id", ""),))
    for one in points:
        if one.get("kind") == "cancel" and one.get("state") == "open":
            return points, ("the cancel %s of this lane is still open, so "
                            "nothing is sent until it ends"
                            % (one.get("episode"),))
    return points, None


def _wake_with_reason(governor, target, view, stamp, model=None, plan=None):
    """An idle lane is prompted only with a recorded reason (W6, N9).

    The reason list's first fact is whether the lane is held: a held lane wakes
    nothing, and a due watch it was owed is spent and named in this answer
    (GOV-2's first state, P-4). Only an unheld lane's due reasons are woken,
    one per tick.
    """
    if not view.session_id:
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "detail": "the lane is idle with no session to wake"}
    conn = governor.store().connection()
    in_flight = _in_flight(conn, target.lane)
    if in_flight:
        # the lane's wake is written down and cannot be settled (yet): nothing
        # is dispatched to this lane — no other reason either — and no watch is
        # spent, because a second send or a spend here would decide by guess
        # what only the settlement may answer (r3). The gate is the lane's, not
        # one reason's: a wake the host cannot vouch for is one lane on hold.
        return {"target": target.key, "state": "no_start",
                "lane": target.lane, "session_id": view.session_id,
                "reason_id": None, "code": ifc.ADAPTER_UNKNOWN,
                "detail": "the lane's wake is not settled, so nothing is "
                          "dispatched to it: %s" % ", ".join(sorted(in_flight))}
    retry_config = governor.config.get("retry") if isinstance(
        governor.config.get("retry"), dict) else {}
    ok, collected = _guarded("reasons %s" % target.lane, reasons.collect,
                             governor, target.lane, view,
                             target.tracker_ticket, stamp,
                             retry_config.get("wait_base_s"))
    if not ok:
        return {"target": target.key, "state": "refused", "code": collected.code,
                "detail": "the reasons cannot be read: %s" % collected.detail}
    held_rows = collected.get("held") or []
    if held_rows:
        # a held lane asks nothing more, and the tick names why (GOV-2, GOV-3)
        return {"target": target.key, "state": "held",
                "lane": target.lane, "session_id": view.session_id,
                "reason_id": held_rows[-1].get("reason_id"),
                "reason_kind": held_rows[-1].get("kind"),
                "why": held_rows[-1].get("why"),
                "failure": held_rows[-1].get("failure"),
                "code": ifc.POLICY_REFUSED,
                "spent_watches": collected.get("spent") or [],
                "dropped": collected.get("dropped") or [],
                "detail": "held: %s" % (held_rows[-1].get("why") or
                                        "a reason the plan does not wake")}
    waiting = collected.get("due") or []
    if not waiting:
        # a lane that has never had its first prompt is due, whatever else is
        # quiet here (X1): the reason carries the start's own prompt id
        first_reason(governor, target.lane, view.session_id, at=stamp)
        waiting = reasons.due(conn, target.lane, stamp)
    # GOV-4: a stop leaves 0 tasks. Two facts about **now** are asked before
    # anything is sent (A): a standing hold of the register that covers this
    # lane's stop, whatever other stop rows exist, and a cancel of this lane
    # that is still open. While either stands nothing is sent and nothing is
    # consumed — what the owner writes meanwhile waits and goes out once after
    # it. What the cancel settled was settled by the stop itself, at its own
    # pass (#5), so the reasons read here are already the ones that survive it,
    # and a hold settles nothing (C: its work goes out once on release).
    ok, read = _guarded("stop %s" % target.lane, _stop_now, governor,
                        view.session_id)
    if not ok:
        return {"target": target.key, "state": "refused", "code": read.code,
                "detail": "the stop of this lane cannot be read, so nothing "
                          "is sent after it: %s" % read.detail}
    points, held_now = read
    if held_now:
        # the hold that stops this lane still stands, or its cancel is still
        # open: nothing is sent and nothing consumed (the reason waits)
        return {"target": target.key, "state": "held", "lane": target.lane,
                "session_id": view.session_id, "reason_id": None,
                "why": held_now, "code": ifc.POLICY_REFUSED,
                "detail": held_now}
    import upkeep
    cancels = [one for one in points if one.get("kind") == "cancel"]
    if cancels:
        # what a cancel settles was dropped at its own pass (the stop's own
        # rule, in every lane it named); a reason this lane's input read has
        # just made cannot have been there then, so the lane about to be woken
        # asks the same rule again for itself
        ok, dropped = _guarded("settle %s" % target.lane, upkeep.drop_settled,
                               governor, [target.lane], cancels, stamp)
        if not ok:
            return {"target": target.key, "state": "refused",
                    "code": dropped.code,
                    "detail": "what the stop settled cannot be read: %s"
                              % dropped.detail}
        waiting = [one for one in waiting
                   if one.get("reason_id") not in
                   {row["reason_id"] for row in dropped}]
    if not waiting:
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "reason_id": None,
                "detail": "no reason to wake this lane, so its slot goes back"}
    reason = waiting[0]
    return _wake(governor, target, view, reason, stamp, model=model,
                 collect_seq=collected.get("seen_seq"))


def _wake(governor, target, view, reason, stamp, model=None, collect_seq=None):
    """One wake for one recorded reason; its id is the prompt's own id."""
    conn = governor.store().connection()
    row = conn.execute("SELECT * FROM sessions WHERE sid=?",
                       (view.session_id,)).fetchone()
    lease = conn.execute("SELECT * FROM leases WHERE id=?",
                         (row["lease_id"],)).fetchone() if row is not None \
        and row["lease_id"] else None
    if lease is None or lease["state"] != "held":
        # a wake holds the session's lease: without one the slot it takes would
        # link to nothing and the sweep would free it under a running turn
        # (X2). The row is moved to the new lease in the same breath.
        ok, made = _guarded("lease %s" % target.lane, _lease, governor, stamp,
                            target.lane)
        if not ok:
            return {"target": target.key, "state": "refused", "code": made.code,
                    "detail": "no lease for the wake: %s" % made.detail}
        _scope, lease = made
        conn.execute("UPDATE sessions SET lease_id=? WHERE sid=?",
                     (lease.lease_id, view.session_id))
        conn.commit()
        lease = conn.execute("SELECT * FROM leases WHERE id=?",
                             (lease.lease_id,)).fetchone()
    # the slot key is the session's own held slot when it has one: a wake reuses
    # it, and a refused wake gives back the very key the take was made with
    # (W14: the adapter releases under that key, not under the lease's scope).
    # Without one the wake takes under the lease's scope and the slot is renamed
    # to the session id afterwards, the way a start does — a slot the session
    # does not own is one the sweep could free under a running turn (X2).
    held = [one for one in governor.leases().held_slots()
            if str(one.session_id).casefold() == str(view.session_id).casefold()]
    if held:
        slot_key = held[0].session_id
    elif lease is not None:
        slot_key = lease["scope"]
    else:
        slot_key = "%s/%s" % (target.lane, view.session_id)
    lease_id = lease["id"] if lease is not None else ""
    # the prompt id is the reason's own **ledger identity**: a fixed-length
    # digest of it, written into the reason's row when the reason was recorded
    # and read from there ever after (BD-1). A row from before that release
    # carries none and keeps the formula it landed under (`reasons.prompt_id`),
    # so an upgrade recognises the prompt the host already took.
    prompt_id = reasons.prompt_id(target.lane, reason)
    record = {"target": target.key, "state": "woken", "lane": target.lane,
              "session_id": view.session_id, "reason_id": reason["reason_id"],
              "reason": reason.get("kind"), "prompt_id": prompt_id}
    # a lane that never had its first prompt is sent the **same order** the
    # start would have sent, under the same id; any other wake says what
    # happened and names the order file in one line
    first = str(reason.get("reason_id") or "").startswith("first:")
    order_seq = None
    try:
        import lane_order
        if first:
            # the ledger as the order is put together: input written after this
            # read is news, never swallowed by the order that did not carry it
            order_seq = reasons._ledger_seq(conn)
            order = lane_order.stored(governor.config,
                                      target.tracker_ticket,
                                      sid=view.session_id) \
                or lane_order.text(governor, target, sid=view.session_id)
            text = order["text"]
            record["order_digest"] = order["digest"]
            record["order_file"] = order["file"]
        else:
            text = lane_order.wake_text(governor, target, reason)
    except lane_order.LaneOrderRefused as exc:
        record.update(state="refused", code=exc.code, detail=exc.detail)
        return record
    # LED-6: the wake's prompt is in its record before the send (as the start's)
    # and its **intent** is written down before that: what the lane was told is
    # on the ledger before the host is asked, so a death in between is settled
    # by the next tick's read of the host, never guessed (BD-3)
    intent = _open_intent(governor, target.lane, view.session_id, reason,
                          prompt_id, stamp, collect_seq=collect_seq)
    note = _note_prompt(governor, target.lane, view.session_id, prompt_id,
                        "wake", stamp,
                        order_digest=record.get("order_digest"),
                        order_file=record.get("order_file"), text=text,
                        order_seq=order_seq)
    ok, sent = _guarded("wake %s" % target.lane, governor.host.wake,
                        view.session_id, text,
                        prompt_id, lane=target.lane, slot_key=slot_key,
                        lease_id=lease_id, model=model)
    if not ok:
        record.update(state="refused", code=sent.code, detail=sent.detail)
        return record
    state = getattr(sent, "state", "unknown")
    if state == "done":
        _note_sent(governor, target.lane, note, stamp)
    if state == "done" and not held and getattr(sent, "slot_id", None):
        ok, renamed = _guarded("rename %s" % target.lane, caps.rename_slot,
                               governor.leases(), sent.slot_id, slot_key,
                               view.session_id)
        if not ok:
            record.update(state="refused", code=renamed.code,
                          detail="the wake's slot was not renamed: %s"
                                 % renamed.detail)
            return record
    if state == "done":
        landed = _land_wake(governor, intent, stamp)
        _settle_intent(governor, intent, "landed", stamp)
        record["spent_watches"] = landed.get("spent") or []
        if landed.get("spent_failed"):
            record["spent_detail"] = landed["spent_failed"]
        record["delivery"] = getattr(sent, "detail", "")
        return record
    if state == "not_done":
        # the host says it did not land: the reason stays pending and the next
        # tick's ordinary wake sends it under the same id
        _settle_intent(governor, intent, "not_landed", stamp)
        record.update(state="refused", code=getattr(sent, "code", None)
                      or ifc.ADAPTER_UNKNOWN,
                      detail=getattr(sent, "detail", ""))
        return record
    # the outcome is unknown: the intent stays open, and the next tick settles
    # it by asking the host before it judges any turn of this lane (BD-3)
    record.update(state="unresolved", code=getattr(sent, "code", None)
                  or ifc.ADAPTER_UNKNOWN, detail=getattr(sent, "detail", ""))
    return record


#: The characters a prompt id may carry as they stand: the alphabet of the host's
#: own path segments, and nothing a URL would quote.
ID_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                    "abcdefghijklmnopqrstuvwxyz0123456789.-")


def _id_bytes(text):
    """One identity's bytes, encoded **one to one** into the host's safe characters.

    `_` introduces a byte as two hex digits and is itself encoded, so the map is
    injective: two identities that differ anywhere are two prompt ids. Folding a
    run of unsafe characters to one `-` (the old way) made `watch:CI run 1` and
    `watch:CI-run-1` one prompt id, so the second wake was answered `40927` as
    "already landed" and its deadline was lost (BD-1).
    """
    out = []
    for one in str(text or "").encode("utf-8"):
        char = chr(one)
        out.append(char if char in ID_SAFE else "_%02x" % one)
    return "".join(out)


def prompt_id_for(identity):
    """One prompt id per identity — a session's start, for ever.

    The id is derived from the identity the caller names and not from a name
    cleaned up beside it: the host echoes it back inside a path segment, so every
    character outside `[A-Za-z0-9.-]` is **encoded, never folded**, and no two
    identities share a prompt id. It is a pure function of that identity, so the
    same start after a crash or a restore carries the same id — the host answers
    40927 for it and the text is never sent twice. A **wake's** id is
    `reasons.reason_prompt_id`'s fixed-length digest, written into the reason's
    row (BD-1); this one is the start's, whose identity is bounded by the
    session id.
    """
    return "gov-%s" % (_id_bytes(identity) or "reason")


def _note_wake(governor, lane, reason, prompt_id, sid, at=None,
               intent_seq=None, collect_seq=None):
    """The wake's own record: one per reason, so the next tick reads it.

    `intent_seq` is the seq of the row that wrote the wake down **before** its
    prompt (`_open_intent`): the wake counts from there, never from when the
    settlement happened to write this record, so a watch armed between the two
    counts in full (BD-3). `collect_seq` is the ledger as `collect` found it,
    which is how far this wake's news reached (r2).
    """
    conn = governor.store().connection()
    body = {"reason_id": reason["reason_id"], "kind": reason.get("kind"),
            "prompt_id": prompt_id, "session_id": sid,
            "at": clock.now(at)}
    if intent_seq is not None:
        body["intent_seq"] = int(intent_seq)
    if collect_seq is not None:
        body["collect_seq"] = int(collect_seq)
    revision = governor.store().current_revision(conn, reasons.WAKE, lane)
    try:
        governor.store().append(conn, ifc.Event(
            event_id="wake:%s:%s" % (lane, reason["reason_id"]), kind="decision",
            entity_type=reasons.WAKE, entity_id=lane, at=clock.now(at),
            payload=body), revision)
    except ifc.InterfaceRefused:
        pass
    return body


#: A wake written down before its prompt (BD-3): one entity per lane, a row when
#: the wake is intended and a settlement when the host's answer is known. The
#: tick reads the open ones **before** it scans any ended turn, so a wake that
#: landed before a death spends its watches before a turn is judged.
WAKE_INTENT = "wake_intent"


def wake_intents(conn, lane=None):
    """The wake intents not settled yet, latest per (lane, reason), with the seq."""
    latest = {}
    for row in conn.execute("SELECT seq, entity_id, payload FROM events WHERE "
                            "entity_type=? ORDER BY seq", (WAKE_INTENT,)):
        if lane is not None and str(row["entity_id"]) != str(lane):
            continue
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or not body.get("reason_id"):
            continue
        latest[(str(row["entity_id"]), str(body["reason_id"]))] = dict(
            body, lane=str(row["entity_id"]), seq=int(row["seq"]))
    return [one for one in latest.values() if one.get("state") == "open"]


def _in_flight(conn, lane):
    """The reason ids whose wake is written down and not settled yet."""
    return {str(one.get("reason_id")) for one in wake_intents(conn, lane)}


def _open_intent(governor, lane, sid, reason, prompt_id, at=None,
                 collect_seq=None):
    """Write the wake down before its prompt; the row and the seq it holds.

    `collect_seq` is the ledger as `collect` found it: the order up to which
    this wake may be said to have carried the lane's input (r2). The command
    line is a second writer, so an input row can land between that read and this
    row — with a smaller seq than the intent's — and it is news next tick.
    """
    store = governor.store()
    conn = store.connection()
    revision = store.current_revision(conn, WAKE_INTENT, lane)
    body = {"reason_id": reason["reason_id"], "kind": reason.get("kind"),
            "prompt_id": prompt_id, "session_id": sid, "lane": lane,
            "state": "open", "at": clock.now(at)}
    if collect_seq is not None:
        body["collect_seq"] = int(collect_seq)
    event_id = "%s:%s:%s:%d" % (WAKE_INTENT, lane, reason["reason_id"],
                                revision + 1)
    store.append(conn, ifc.Event(event_id=event_id, kind="state",
                                 entity_type=WAKE_INTENT, entity_id=lane,
                                 at=clock.now(at), payload=body), revision)
    row = conn.execute("SELECT seq FROM events WHERE id=?",
                       (event_id,)).fetchone()
    body["seq"] = int(row["seq"]) if row is not None else 0
    return body


def _settle_intent(governor, intent, state, at=None):
    """The intent's other half: `landed`, or `not_landed` (BD-3)."""
    store = governor.store()
    conn = store.connection()
    lane = intent["lane"]
    revision = store.current_revision(conn, WAKE_INTENT, lane)
    body = {"reason_id": intent["reason_id"], "prompt_id": intent["prompt_id"],
            "session_id": intent.get("session_id"), "lane": lane,
            "state": state, "intent_seq": int(intent.get("seq") or 0),
            "at": clock.now(at)}
    event_id = "%s:%s:%s:%s:%d" % (WAKE_INTENT, lane, intent["reason_id"],
                                   state, revision + 1)
    try:
        store.append(conn, ifc.Event(event_id=event_id, kind="state",
                                     entity_type=WAKE_INTENT, entity_id=lane,
                                     at=clock.now(at), payload=body), revision)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise
    return body


def _land_wake(governor, intent, at=None):
    """The wake landed: its row, its reason used, and the watches it spends.

    The row names the **intent's** seq; the spend takes only the watches armed
    before it, so a watch armed after the wake was written down — even in the
    same second, even while this row was still unwritten — counts in full
    (BD-3). A fresh acknowledgement and a duplicate one take the same path.
    """
    lane, sid = intent["lane"], intent.get("session_id")
    # the prompt landed: its note's other half is written here too, so a wake
    # settled by a later tick leaves the session "prompted" as a live send does
    _note_sent(governor, lane, {"prompt_id": intent["prompt_id"]}, at)
    _note_wake(governor, lane, intent, intent["prompt_id"], sid, at,
               intent_seq=intent.get("seq"),
               collect_seq=intent.get("collect_seq"))
    reasons.consume(governor.store(), governor.store().connection(), lane,
                    intent["reason_id"], intent["prompt_id"], at=at)
    ok, spent = _guarded("watches %s" % lane, reasons.spend_watches, governor,
                         lane, sid, at=at, before=intent.get("seq"),
                         why="the lane woke; the watch is spent")
    return {"spent": spent if ok else [],
            "spent_failed": None if ok else getattr(spent, "detail", None)}


def _landed(governor, sid, prompt_id):
    """Did this prompt id land? "landed", "not_landed", or None (unreadable)."""
    host = getattr(governor, "host", None)
    ask = getattr(host, "landed", None)
    if host is None or not sid or not prompt_id or not callable(ask):
        return None
    try:
        seen = ask(sid, prompt_id)
    except Exception:                          # noqa: BLE001 - unreadable is held
        return None
    if seen is False:
        return "landed"
    if seen is True:
        return "not_landed"
    return None


def _ledger_landed(conn, lane, intent):
    """Did the ledger already record this reason's wake for the original session?

    A `sent` note for the intent's prompt id, or the reason's own `wake` row,
    naming the intent's **original** session: the host's later loss of that
    session does not un-send what the ledger saw sent (r3), so a replacement is
    never handed the same directive twice. Both are read by their own event id,
    and a row that names another session is not this intent's.
    """
    sid = str(intent.get("session_id") or "")
    if not sid:
        return False
    checks = (("wake:%s:%s" % (lane, intent["reason_id"]), "session_id"),
              ("prompt:%s:%s:sent" % (lane, intent["prompt_id"]), "sid"))
    for event_id, key in checks:
        row = conn.execute("SELECT payload FROM events WHERE id=?",
                           (event_id,)).fetchone()
        if row is None:
            continue
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and str(body.get(key) or "") == sid:
            return True
    return False


def settle_wake_intents(governor, report=None, at=None):
    """Settle every open wake intent, before the scan judges any turn (BD-3).

    An intent is written before its prompt and settled after. A tick that finds
    one open settles it in this order:

    * the **ledger** first (r3): a `sent` or `wake` row of its own for this
      reason and the intent's original session means landed, whatever became of
      that session since — the host's loss of a session is not evidence that
      the text it acknowledged was never sent;
    * then a session that is closed or missing, which cannot run the prompt and
      cannot be asked: not landed, and the reason goes to the replacement;
    * then the host, by the prompt id: **landed** counts the wake from the
      **intent's** seq (`_land_wake`), so the watches armed before it are spent
      and a watch armed after it counts in full; **not landed** is settled as
      such and this tick's ordinary wake sends it under the same id;
      **unreadable** keeps the intent open, names it, and the lane dispatches
      nothing until it is settled.
    """
    conn = governor.store().connection()
    landed_rows, not_landed, opened, named = [], [], [], []
    for intent in wake_intents(conn):
        lane, sid = intent["lane"], intent.get("session_id")
        if _ledger_landed(conn, lane, intent):
            answer = "landed"
        else:
            row = conn.execute("SELECT state FROM sessions WHERE sid=?",
                               (sid,)).fetchone() if sid else None
            gone = row is None or str(row["state"] or "") in ("closed",
                                                             "missing")
            answer = "not_landed" if gone else _landed(governor, sid,
                                                       intent["prompt_id"])
        if answer == "landed":
            _land_wake(governor, intent, at)
            _settle_intent(governor, intent, "landed", at)
            landed_rows.append({"lane": lane, "reason_id": intent["reason_id"],
                                "prompt_id": intent["prompt_id"],
                                "intent_seq": intent.get("seq")})
            continue
        if answer == "not_landed" or gone:
            _settle_intent(governor, intent, "not_landed", at)
            not_landed.append({"lane": lane, "reason_id": intent["reason_id"]})
            continue
        opened.append(lane)
        one = {"lane": lane, "reason_id": intent["reason_id"],
               "prompt_id": intent["prompt_id"], "code": ifc.ADAPTER_UNKNOWN,
               "why": "the host cannot say whether the wake landed; no turn of "
                      "the lane is judged until it is settled"}
        named.append(one)
        if report is not None:
            report.named.append(one)
    return {"state": "settled" if (landed_rows or not_landed) else "open",
            "landed": landed_rows, "not_landed": not_landed,
            "open": opened, "named": named}


def _settle(governor, lane, view, stamp, report=None):
    """W2 and W3: settle what a previous tick left before this one starts."""
    if view.state == lane_view.STARTING:
        return _settle_start(governor, lane, view, stamp)
    return _settle_gone(governor, lane, view, stamp, report)


def _settle_start(governor, lane, view, stamp):
    """An open intent is settled by its own lease id; nothing is created (W2)."""
    intent_id, slot_key = view.intent, view.slot_key
    if not intent_id:
        _record_intent(governor, lane, "", slot_key or "", "closed", stamp)
        return {"lane": lane, "state": "closed", "detail": "an intent with no "
                                                          "lease id"}
    lease = governor.store().connection().execute(
        "SELECT state FROM leases WHERE id=?", (intent_id,)).fetchone()
    if lease is None or lease["state"] != "held":
        # the lease that would have made this start is gone: the start did not
        # happen, so the intent closes here and the lane may start afresh. To
        # ask the host about a lease the store no longer holds is to wait 600 s
        # for an answer that cannot come.
        _record_intent(governor, lane, intent_id, slot_key, "not_landed", stamp)
        dropped = _drop_lease(governor, _Lease(intent_id), slot_key, lane)
        return {"lane": lane, "state": "closed", "code": ifc.LEASE_NOT_HELD,
                "detail": "its lease is not held, so the start never happened",
                "dropped": dropped}
    ok, binding = _guarded("settle %s" % lane, governor.host.reconcile,
                           intent_id, lane=lane, slot_key=slot_key,
                           slot_id=view.slot_id)
    if not ok:
        return {"lane": lane, "state": "unresolved", "code": binding.code,
                "detail": binding.detail}
    state = getattr(binding, "state", "unknown")
    if state == "done":
        ok, renamed = _guarded("rename %s" % lane, caps.rename_slot,
                               governor.leases(), binding.slot_id,
                               binding.slot_key or slot_key,
                               binding.session_id)
        _record_intent(governor, lane, intent_id, slot_key, "bound", stamp,
                       session_id=binding.session_id)
        return {"lane": lane, "state": "adopted",
                "session_id": binding.session_id,
                "renamed": renamed.get("renamed") if ok else renamed.as_dict()}
    if state == "not_done":
        _record_intent(governor, lane, intent_id, slot_key, "not_landed", stamp)
        dropped = _drop_lease(governor, _Lease(intent_id), slot_key, lane)
        return {"lane": lane, "state": "closed", "code": binding.code,
                "detail": "the create did not land: %s" % binding.detail,
                "dropped": dropped}
    return {"lane": lane, "state": "unresolved", "code": binding.code,
            "detail": "the host cannot say yet, so the intent, the slot and the "
                      "lease all stay: %s" % binding.detail}


def _settle_gone(governor, lane, view, stamp, report=None):
    """W3: the slot and the lease go, the row is closed, one page — no create."""
    conn = governor.store().connection()
    released = {"slot": None, "lease": None}
    if view.slot_id:
        ok, released["slot"] = _guarded(
            "release slot %s" % lane, governor.leases().release_slot,
            view.slot_id, view.session_id)
        if not ok:
            released["slot"] = released["slot"].as_dict()
    row = conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                       (view.session_id,)).fetchone() if view.session_id else None
    if row is not None and row["lease_id"]:
        lease = conn.execute("SELECT * FROM leases WHERE id=?",
                             (row["lease_id"],)).fetchone()
        if lease is not None and lease["state"] == "held":
            ok, got = _guarded("release lease %s" % lane,
                               governor.leases().release, lease["id"],
                               lease["owner_id"], "the session is gone")
            released["lease"] = {"lease": lease["id"],
                                 "released": bool(ok)}
            if not ok:
                released["lease"]["code"] = got.code
    if view.session_id:
        try:
            conn.execute("UPDATE sessions SET state='missing' WHERE sid=?",
                         (view.session_id,))
            conn.commit()
        except Exception:                      # noqa: BLE001 - named below
            released["row"] = "the row cannot be closed"
    page_condition(governor, report, "session_gone",
                    [("lane", lane), ("session", view.session_id)],
                    "The lane's session is gone from the host; the governor "
                    "frees its slot and starts it again.", stamp)
    return {"lane": lane, "state": "gone", "session_id": view.session_id,
            "released": released}


def page_condition(governor, report, code, parts, text, at=None):
    """One page, one condition: the key is the kind and its stable subject (W7)."""
    ok, entry = _guarded("page %s" % code, governor._page, code,
                         pages_module.digest_of(list(parts)), text, report,
                         at=at, parts=list(parts))
    if ok and isinstance(entry, dict) and report is not None:
        report.pages.append(entry)
        entity = entry.get("entity")
        if entity:
            # K1: the condition stays open for this tick; otherwise the tick's
            # own clear closes it and the next tick re-opens a new occurrence
            report.conditions_seen.append(entity)
    return entry if ok else entry.as_dict()


STALL_UNREAD = "stall_unread"


def _unread_since(governor, lane, stamp, why):
    """(since, first): the moment this lane's progress was first unread.

    The fact is the ledger's own note, so a restart does not restart the clock;
    a good reading closes the episode (`since: None`) and the next failure opens
    a new one.
    """
    conn = governor.store().connection()
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? AND "
                       "entity_id=? ORDER BY seq DESC LIMIT 1",
                       (STALL_UNREAD, lane)).fetchone()
    last = {}
    if row is not None:
        try:
            last = json.loads(row[0] or "{}")
        except ValueError:
            last = {}
    since = last.get("since")
    if isinstance(since, str) and since:
        return since, False
    store = governor.store()
    store.append(conn, ifc.Event(
        event_id="stall_unread:%s:%s" % (lane, stamp), kind="note",
        entity_type=STALL_UNREAD, entity_id=lane, at=clock.now(stamp),
        payload={"since": stamp, "why": why, "state": "unread"}),
        store.current_revision(conn, STALL_UNREAD, lane))
    return stamp, True


def _stall_read_again(governor, lane, stamp):
    """A good reading ends the unread episode, once."""
    conn = governor.store().connection()
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? AND "
                       "entity_id=? ORDER BY seq DESC LIMIT 1",
                       (STALL_UNREAD, lane)).fetchone()
    if row is None:
        return None
    try:
        last = json.loads(row[0] or "{}")
    except ValueError:
        return None
    if not last.get("since"):
        return None
    store = governor.store()
    store.append(conn, ifc.Event(
        event_id="stall_unread:%s:%s:read" % (lane, stamp), kind="note",
        entity_type=STALL_UNREAD, entity_id=lane, at=clock.now(stamp),
        payload={"since": None, "until": last["since"], "state": "read"}),
        store.current_revision(conn, STALL_UNREAD, lane))
    return last["since"]


def _missed_progress(governor, target, view, stamp, report=None):
    """GOV-2's missed-progress page: a running turn whose progress stands still.

    The progress fact is the host's own `updated_at` for the session — the one
    timestamp the host moves while its turn does work. **A reading that cannot be
    taken is its own answer** (READ7-B): the dispatch row says
    `measurement_degraded` with the reason, the lane's open stall conditions stay
    **open** (the tick did not read the opposite, so it cannot say they were
    cured), and a page goes out once when the blind spell lasts longer than the
    lane's stall window. One page per stall episode: the condition's key carries
    the progress stamp it stalled at, so a lane that moves again and stalls later
    is a new condition, and the ledger's own record is what stops a second page.
    """
    import liveness
    import pages
    host = getattr(governor, "host", None)
    if host is None or not view.session_id or not hasattr(host, "session"):
        return None
    record, why = None, ""
    try:
        record = host.session(view.session_id)
    except Exception as exc:                   # noqa: BLE001 - unreadable, named
        why = "the session cannot be read (%s: %s)" % (
            getattr(exc, "code", None) or type(exc).__name__,
            str(getattr(exc, "detail", "") or exc)[:160])
    progress = getattr(record, "updated_at", None) if record is not None else None
    if isinstance(progress, bool) or not isinstance(progress, (int, float)):
        if not why:
            why = ("the host states no progress: updated_at is %r"
                   % (progress,))
        return _degraded(governor, target, view, stamp, report, why)
    _stall_read_again(governor, target.lane, stamp)
    now_s = clock.epoch(stamp)
    if now_s is None:
        return None
    last = float(progress) / 1000.0
    turn = liveness.Turn(lane=target.lane, turn_id=view.session_id,
                         started_at=last, last_progress_at=last)
    flag = liveness.flag(turn, now_s)
    if flag is None:
        return None
    return page_condition(
        governor, report, "missed_progress",
        [("lane", target.lane), ("session", view.session_id),
         ("since", int(progress))],
        "The governor has seen no progress from this lane for %d s (its window "
        "is %d s): the lane is watched, not restarted."
        % (int(flag["silent_s"]), int(flag["window_s"])), stamp)


def _degraded(governor, target, view, stamp, report, why):
    """A stall nobody read: named, its conditions kept open, one page after the window."""
    import liveness
    import pages
    since, _first = _unread_since(governor, target.lane, stamp, why)
    conn = governor.store().connection()
    kept = pages.open_conditions(conn, code="missed_progress",
                                 part=("lane", target.lane))
    if report is not None:
        for one in kept:
            if one["entity"] not in report.conditions_blind:
                report.conditions_blind.append(one["entity"])
    body = {"state": "measurement_degraded", "why": why,
            "session": view.session_id, "since": since,
            "conditions_kept_open": [one["entity"] for one in kept]}
    start_s = clock.epoch(since)
    now_s = clock.epoch(stamp)
    if start_s is not None and now_s is not None \
            and (now_s - start_s) >= liveness.WINDOW_S:
        body["page"] = page_condition(
            governor, report, "missed_progress_unread",
            [("lane", target.lane), ("since", since)],
            "The governor cannot read this lane's progress (%s) and has not "
            "read it for %d s (its window is %d s): nothing watches this lane "
            "until the host answers, and its stall condition is kept open."
            % (why, int(now_s - start_s), int(liveness.WINDOW_S)), stamp)
    return body


# -- the ask as its own open item (W9, B14) --------------------------------
ENTITY_ASK_ITEM = "close_ask"
ASK_PENDING = "pending"
ASK_ASKED = "asked"


def note_close_ask(governor, sid, at=None):
    """A closed session owes one Done ask; the item is open until it is made.

    A close that is read twice (the pair's own `already_closed` answer, a
    restarted tick) owes nothing new: an item already asked is not reopened, so
    one session carries one ask.
    """
    conn = governor.store().connection()
    latest = [one for one in _ask_items(conn, sid)]
    if latest and latest[-1].get("state") == ASK_ASKED:
        return dict(latest[-1], state=ASK_ASKED, repeated=True)
    row = conn.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
    lane = row["lane"] if row is not None else None
    body = {"sid": sid, "lane": lane, "state": ASK_PENDING,
            "at": clock.now(at), "attempts": 0}
    revision = governor.store().current_revision(conn, ENTITY_ASK_ITEM, sid)
    try:
        governor.store().append(conn, ifc.Event(
            event_id="close_ask:%s:%d" % (sid, revision + 1), kind="decision",
            entity_type=ENTITY_ASK_ITEM, entity_id=sid, at=clock.now(at),
            payload=body), revision)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise
    return body


def _ask_items(conn, sid=None):
    """The ask items' payloads in order, for one session or for all."""
    if sid is None:
        rows = conn.execute("SELECT payload FROM events WHERE entity_type=? "
                            "ORDER BY seq", (ENTITY_ASK_ITEM,))
    else:
        rows = conn.execute("SELECT payload FROM events WHERE entity_type=? "
                            "AND entity_id=? ORDER BY seq", (ENTITY_ASK_ITEM,
                                                             sid))
    out = []
    for row in rows:
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict):
            out.append(body)
    return out


def pending_asks(conn):
    """Every closed session whose Done ask is still open, oldest first."""
    latest = {}
    for body in _ask_items(conn):
        latest[body.get("sid")] = body
    return [body for body in latest.values()
            if body.get("state") == ASK_PENDING and body.get("sid")]


def settle_asks(governor, at=None):
    """Make every open ask that can be made now; the rest wait for a later tick."""
    conn = governor.store().connection()
    made, waiting = [], []
    for item in pending_asks(conn):
        ok, answer = _guarded("ask %s" % item["sid"], ask_after_close, governor,
                              item["sid"], at)
        if not ok:
            answer = {"state": "refused", "code": answer.code,
                      "detail": answer.detail}
        state = answer.get("state")
        if state == "asked":
            body = {"sid": item["sid"], "lane": item.get("lane"),
                    "state": ASK_ASKED, "ticket": answer.get("ticket"),
                    "pr": answer.get("pr"), "at": clock.now(at),
                    "attempts": int(item.get("attempts") or 0) + 1}
            revision = governor.store().current_revision(
                conn, ENTITY_ASK_ITEM, item["sid"])
            governor.store().append(conn, ifc.Event(
                event_id="close_ask:%s:%d" % (item["sid"], revision + 1),
                kind="decision", entity_type=ENTITY_ASK_ITEM,
                entity_id=item["sid"], at=clock.now(at), payload=body),
                revision)
            made.append(body)
            continue
        # the refusal's own words travel with the waiting item: a code alone
        # (`lease_held`) does not name the lease the operator has to look at
        waiting.append(dict(item, last=state,
                            code=answer.get("code"),
                            detail=answer.get("detail"),
                            attempts=int(item.get("attempts") or 0) + 1))
    # AUT-5/AUT-7: the step, setting and ruling questions the governor itself
    # can put to the owner (the Done question above is the close's own)
    import owner_asks
    try:
        others = owner_asks.ask_now(governor, at=at)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        others = {"state": "refused", "asked": [], "refused": [
            {"code": getattr(exc, "code", None) or type(exc).__name__,
             "detail": str(exc)[:300]}], "nothing": [], "paged": []}
    return {"made": made, "waiting": waiting, "owner": others}


# -- the record helpers ----------------------------------------------------
def _lease(governor, key, lane):
    """One lease, one owner string, one key: the start's own (W4)."""
    key = "%s/%s" % (lane, uuid.uuid4().hex[:12])
    try:
        return key, governor.leases().acquire(
            "session", key, _owner(lane), (ifc.ProcessIdentity.current(),),
            governor.host.ttl_seconds if governor.host is not None else 14400)
    except ifc.InterfaceRefused as exc:
        raise DispatchRefused("start", exc.code, exc.detail) from None


class _Lease:
    """A lease known by its id, for the one field a release needs."""

    def __init__(self, lease_id):
        self.lease_id = lease_id


def _activity(host, sid):
    """The session's activity word, through the adapter's one call (S7a-A's seam)."""
    record = host.session(sid)
    return getattr(record, "activity", None) or (
        "idle" if getattr(record, "busy", False) is False else "busy")


def _seat(governor, target, models=None, lock=None, observed=None):
    """S7a-C's seat verdict, under the one contract the tick gives it (Y1).

    `hook(target, models=..., lock=..., observed=...)`, called **once**: the
    lock and the readings are the tick's own (read once per tick, only when a
    start is due), the roster is the tick's, and the answer names the model the
    create states. No hook at all is a refusal — GOV-5: a seat nobody checked
    does not run — and a hook whose signature is not this one is a refusal with
    its own name, never a second guess at what it wanted.
    """
    ok, call = _guarded("hook seats", _hook, "seats")
    if not ok:
        raise DispatchRefused("seat", call.code, call.detail)
    if call is None:
        raise DispatchRefused(
            "seat", ifc.POLICY_REFUSED,
            "no seat table: GOV-5 refuses a start no seat was checked for (a "
            "test without a seat registers the kit's stand-in on purpose)")
    try:
        body = call(target, models=models, lock=lock, observed=observed)
    except TypeError as exc:
        raise DispatchRefused(
            "seat", ifc.ADAPTER_REFUSED,
            "the seats hook does not take (target, models, lock, observed): %s"
            % (str(exc)[:200],)) from None
    if not isinstance(body, dict):
        raise DispatchRefused("seat", ifc.ADAPTER_REFUSED,
                              "the seats hook answered %s, not a verdict"
                              % type(body).__name__)
    return body


def _hook(name):
    import gov
    return gov.hook(name)


def _load_lock(governor=None):
    """The host-capability lock, read through the one loader (Y1, RUN-1).

    The config may name the file (`lock`); without one the loader's own default
    applies. A lock that cannot be read or does not validate is a refusal with
    the check's own code and the loader's own words — a seat that runs against a
    lock nobody could read is a seat nobody checked.
    """
    import preflight
    path = getattr(governor, "lock_path", None)
    try:
        return preflight.load_lock(path)
    except preflight.LockRefused as exc:
        raise DispatchRefused(
            "lock", ifc.CHECK_REFUSED,
            "the lock cannot be read: " + "; ".join(
                str(one) for one in (exc.problems or [])[:4])) from None


def _observed():
    """The host-capability readings this machine gives (core/preflight)."""
    import preflight
    return preflight.observe_all()


def seat_inputs(governor, cache):
    """(lock, observed, ns) for this tick, read at most once (Y1).

    Only called when a start is actually due, so a tick with nothing to start
    pays nothing; the cost is measured and recorded in the tick's report. An
    unreadable lock is a refusal under its own code, never a seat that runs
    unguarded.
    """
    if "seat" in cache:
        return cache["seat"]
    started = time.perf_counter_ns()
    ok, lock = _guarded("lock", _load_lock, governor)
    if not ok:
        cache["seat"] = lock
        return lock
    ok, seen = _guarded("observe", _observed)
    if not ok:
        cache["seat"] = seen
        return seen
    value = {"lock": lock, "observed": seen,
             "ns": time.perf_counter_ns() - started}
    cache["seat"] = value
    return value


def _council_round(governor, target, plan):
    """COU-2: a generated plan needs the council's own PASS for its digest."""
    import council_gate
    return council_gate.require(governor, target, (plan or {}).get("digest"))


def _plan(governor, target):
    """S-PLN-C's `dispatchable` before the start, and the plan digest it names."""
    ok, call = _guarded("hook plan", _hook, "plan")
    if not ok:
        raise DispatchRefused("plan", call.code, call.detail)
    if call is None:
        return {"ok": True, "digest": None, "by": "no plan gate"}
    body = call(target)
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise DispatchRefused(
            "plan", (body or {}).get("code", ifc.POLICY_REFUSED) if
            isinstance(body, dict) else ifc.POLICY_REFUSED,
            "the plan gate refused %r: %s" % (
                target.key, (body or {}).get("detail") if isinstance(body, dict)
                else "no answer"))
    return body


def _record_intent(governor, lane, lease_id, slot_key, state, at=None,
                   session_id=None):
    entity = "start_intent"
    revision = governor.store().current_revision(
        governor.store().connection(), entity, lane)
    body = {"state": state, "lease_id": lease_id, "slot_key": slot_key,
            "lane": lane, "at": clock.now(at)}
    if session_id:
        body["session_id"] = session_id
    governor.store().append(governor.store().connection(), ifc.Event(
        event_id="start_intent:%s:%d" % (lane, revision + 1), kind="state",
        entity_type=entity, entity_id=lane, at=clock.now(at),
        payload=body), revision)
    return body


def _bind_run(governor, binding, target, plan=None, at=None):
    """S6-A's `Ledger.bind_run`: the session bound to its run and its branch."""
    ledger = governor.store()
    run_id = binding.slot_key or binding.session_id
    branch = "step/" + str(target.lane).strip("/")
    call = getattr(ledger, "bind_run", None)
    body = {"run_id": run_id, "branch": branch, "session_id": binding.session_id,
            "plan": plan}
    if lane_workspace.placed(governor, clone=_prepared(governor)):
        body["worktree"] = lane_workspace.folder_of(governor,
                                                    target.lane)["path"]
    if not callable(call):
        body["bound"] = False
        body["why"] = "this ledger has no bind_run (S6-A's seam)"
        _append(ledger, governor.store().connection(), ifc.Event(
            event_id="run_bind:%s:1" % run_id, kind="state",
            entity_type="run", entity_id=run_id, at=clock.now(at),
            payload=body))
        return body
    conn = governor.store().connection()
    step = "ticket"
    try:
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (target.tracker_ticket,)).fetchone() is None:
            ledger.create_ticket(conn, target.tracker_ticket,
                                 "the lane %s" % target.lane, at=clock.now(at))
        step = "run"
        if conn.execute("SELECT 1 FROM runs WHERE id=?",
                        (run_id,)).fetchone() is None:
            # a session made again after the host lost the first one is the
            # ticket's next attempt, not a second first one (X7)
            attempt = int(conn.execute(
                "SELECT COUNT(*) FROM runs WHERE ticket_key=?",
                (target.tracker_ticket,)).fetchone()[0]) + 1
            ledger.open_run(conn, run_id, target.tracker_ticket,
                            attempt_no=attempt, at=clock.now(at))
        step = "bind"
        revision = ledger.current_revision(conn, "run", run_id)
        call(conn, run_id, binding.session_id, branch, revision,
             at=clock.now(at))
        # PLN-5: a bound run is the run that is coding, so its state is ACTIVE
        # from here; `plan_watch.watch` pauses exactly an ACTIVE or PAUSED run,
        # and a run left CREATED is one no plan edit can ever stop
        step = "active"
        state = conn.execute("SELECT state FROM runs WHERE id=?",
                             (run_id,)).fetchone()[0]
        advance = getattr(ledger, "advance_run", None)
        if state == "CREATED" and callable(advance):
            advance(conn, run_id, "ACTIVE",
                    ledger.current_revision(conn, "run", run_id),
                    at=clock.now(at), reason="the lane started")
        body["bound"] = True
    except (ifc.InterfaceRefused, TypeError) as exc:
        body["bound"] = False
        body["why"] = "%s: %s: %s" % (step, getattr(exc, "code",
                                                    type(exc).__name__),
                                      str(exc)[:200])
    return body


def _owner(lane):
    """The one owner string of a lane's lease, from acquire to release (W4)."""
    return "governor/%s" % str(lane).strip("/")


def _drop_lease(governor, lease, slot_key, lane=None):
    """Give the lease back with the owner it was taken under (W4).

    A refused start releases it here; the release is not swallowed — a failure
    is recorded in the answer as a code, so a leak is named in the tick rather
    than hidden. The slot the start took goes with it.
    """
    dropped = {"slot": None, "lease": None}
    if slot_key:
        row = governor.store().connection().execute(
            "SELECT id, session_id FROM slot_leases WHERE state='held' AND "
            "lease_id=?", (lease.lease_id,)).fetchone()
        if row is not None:
            try:
                governor.leases().release_slot(row["id"], row["session_id"])
                dropped["slot"] = row["id"]
            except ifc.InterfaceRefused as exc:
                dropped["slot"] = {"code": exc.code, "detail": exc.detail}
    try:
        governor.leases().release(lease.lease_id, _owner(lane or ""),
                                  "the start did not happen")
        dropped["lease"] = lease.lease_id
    except ifc.InterfaceRefused as exc:
        dropped["lease"] = {"code": exc.code, "detail": exc.detail}
    return dropped
