#!/usr/bin/env python3
"""upkeep — the governor's own housekeeping, one call from the tick each.

The checks a tick runs about its own house, kept in one place so `tick.py` and
`dispatch.py` carry a call line rather than the bodies:

  * **the stop it proves** (GOV-4, plan 138). A lane ends in `gov/stop.py` and
    nowhere else: the operator's `cancel` in the spool, and a hold whose scope is
    the action `stop`, both come through `stop_lane`, whose answer says what was
    proven stopped (every session of the tree read, idle, no queued prompt, no
    recorded process left) and what was not. A stop that cannot be proven pages
    once (`stop_unproven`), and the page's key carries the reason, so the same
    unproven stop is one page and a new one is a new page.
  * **the anchor it posts** (LED-1 R21/R22, plan 130) — package 3.
  * **the usage it records** (GOV-5 R18, plan 140) — package 4.
  * **the figures `doctor` reads** (OPS-1, plan 194) — package 4.

Nothing here writes a store row of its own: the sessions and the processes come
from `control.db`, the stop goes through `gov/stop.py`, the page through the
tick's own page path.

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
import stop as stop_module  # noqa: E402

INTERFACE = "Upkeep"
#: A session that is over: nothing of it is left to stop (its children are still
#: followed — the tree is walked by `parent_sid`, not by state).
ENDED = ("closed", "missing")
#: The action a hold's scope names when the hold ends a lane (GOV-4 through
#: AUT-1's register: a hold on an action gates that action for every lane).
STOP_ACTION = "stop"
#: One stop's own bounds: the read-back is looped, never slept through.
STOP_WAIT_S = 0.2
STOP_DEADLINE_S = 2.0


class UpkeepRefused(RuntimeError):
    """One typed refusal of the housekeeping; the tick records its code."""

    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError("%r is not a documented refusal code" % (code,))
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s" % (INTERFACE, call, code,
                                                  ": " + detail if detail else ""))


class _Note(object):
    """A page's refusal has somewhere to be named when no tick record is open."""

    def __init__(self):
        self.named = []
        self.pages = []
        self.conditions_seen = []


# -- the tree the store names ----------------------------------------------
def tree(conn, scope):
    """Every session `scope` names (a lane or a sprint) and its descendants."""
    rows = [dict(one) for one in conn.execute(
        "SELECT sid, parent_sid, name, lane, sprint, lease_id, state "
        "FROM sessions").fetchall()]
    chosen = {one["sid"] for one in rows
              if one["sid"] and (one.get("lane") == scope
                                 or one.get("sprint") == scope)
              and one.get("state") not in ENDED}
    grown = True
    while grown:
        grown = False
        for one in rows:
            if one["sid"] in chosen or not one["sid"]:
                continue
            if one.get("parent_sid") in chosen:
                chosen.add(one["sid"])
                grown = True
    return [one for one in rows if one["sid"] in chosen]


def recorded(conn, sessions):
    """The processes the store recorded for a session's turns.

    None, and said so: a session's lease names the governor that created it
    (`dispatch._bind_run` takes it with its own process), not the host's turn
    processes, and this build records no per-turn process anywhere (S3's
    observation is not a store row). The read-back therefore proves the host's
    own answer — activity and queue — and the answer names what it could not
    prove rather than guessing a process list.
    """
    return []


def _process_note(observed):
    if observed:
        return "the recorded processes are read back by pid and creation time"
    return ("the store records no turn process for these sessions: the "
            "read-back is the host's own (activity and queue)")


def _proven(report):
    """What the read-back proved, in the words the answer carries."""
    readback = (report or {}).get("readback") or {}
    idle, queued, failed = [], [], []
    for sid, one in sorted(readback.items()):
        if not isinstance(one, dict):
            failed.append(sid)
            continue
        if one.get("activity") == "idle":
            idle.append(sid)
        elif one.get("activity") is not None:
            failed.append(sid)
        if one.get("queued"):
            queued.append(sid)
    return {"quiet": bool((report or {}).get("quiet")),
            "sessions": len(readback), "idle": idle,
            "with_a_queued_prompt": queued, "unreadable_or_busy": failed,
            "sessions_observed_before": len(((report or {}).get("before") or {}))}


def stop_lane(governor, scope, at=None, why="", report=None):
    """Stop one lane (or sprint) through `gov/stop.py`; answer what was proven.

    `scope` names a lane or a sprint; the tree is every session the store has
    for it, children included, and the processes are the ones recorded on those
    sessions' leases. Nothing is invented: a tree the store does not name is
    `no_sessions`, and a stop whose read-back is not quiet is `not_proven` with
    the failures listed and one page.
    """
    conn = governor.store().connection()
    sessions = tree(conn, scope)
    if not sessions:
        return {"state": "no_sessions", "scope": scope, "why": why,
                "stopped": True, "proven": {"sessions": 0, "quiet": True},
                "failures": [], "sessions_named": []}
    host = getattr(governor, "host", None)
    if host is None:
        body = {"state": "no_host", "scope": scope, "why": why,
                "stopped": False, "sessions_named": [one["sid"] for one in sessions],
                "failures": ["the governor has no session host to stop through"]}
        return _page_unproven(governor, scope, body, at, report)
    observed = recorded(conn, sessions)
    stopped = None
    failures = []
    try:
        stopped = stop_module.stop(host, sessions, observed=observed,
                                   wait_seconds=STOP_WAIT_S,
                                   deadline_s=STOP_DEADLINE_S)
    except stop_module.StopRefused as exc:
        stopped = getattr(exc, "report", None) or {}
        failures = list((stopped or {}).get("failures") or ()) or [
            str(exc.detail or exc.code)]
    quiet = bool((stopped or {}).get("quiet"))
    body = {"state": "stopped" if quiet else "not_proven", "scope": scope,
            "why": why, "stopped": quiet,
            "sessions_named": [one["sid"] for one in sessions],
            "readback": (stopped or {}).get("readback") or {},
            "aborted": (stopped or {}).get("aborted") or [],
            "abort_refusals": (stopped or {}).get("abort_refusals") or [],
            "notes": (stopped or {}).get("notes") or [],
            "killed": (stopped or {}).get("killed"),
            "processes_recorded": observed,
            "process_note": _process_note(observed),
            "proven": _proven(stopped), "failures": failures}
    if not quiet:
        return _page_unproven(governor, scope, body, at, report)
    return body


def _page_unproven(governor, scope, body, at, report):
    """One page per unproven stop and its reason (LED-4's key discipline)."""
    failures = [str(one) for one in (body.get("failures") or ())]
    reason = failures[0] if failures else "the read-back is not quiet"
    import pages as pages_module
    place = report if report is not None else _Note()
    entry = governor._page("stop_unproven",
                           pages_module.digest_of([("scope", scope),
                                                   ("why", reason)]),
                           "The governor could not prove that %s stopped: %s"
                           % (scope, reason), place, at=at)
    body["page"] = entry
    if report is not None and isinstance(entry, dict):
        report.pages.append(entry)
    return body


# -- the operator's cancel --------------------------------------------------
def cancel(governor, report=None, at=None):
    """The spool verb `cancel`: stop what it names, and answer what was proven.

    `ops.cancel` writes the request; the governor is the only applier, so the
    answer in the spool is the operator's receipt: the sessions it named, what
    the read-back proved, and every failure. A cancel that names no lane and no
    ticket is refused here, never applied to a guess.
    """
    def handler(conn, ledger, request):
        payload = request.payload if isinstance(request.payload, dict) else {}
        scope = payload.get("scope")
        ticket = getattr(request, "ticket_key", None)
        if not scope and ticket:
            row = conn.execute("SELECT lane FROM tickets WHERE key=?",
                               (ticket,)).fetchone()
            scope = row["lane"] if row is not None else None
        if not scope:
            raise ifc.InterfaceRefused(
                INTERFACE, "cancel", ifc.ARGUMENT_MISSING,
                "a cancel names a lane or a sprint (`scope`) or a ticket whose "
                "lane the ledger knows")
        body = stop_lane(governor, scope, at=at,
                         why="an operator's cancel (%s)" % request.request_id,
                         report=report)
        body["verb"] = "cancel"
        body["request_id"] = request.request_id
        return body
    return handler


# -- the hold that ends a lane ---------------------------------------------
def stop_held(governor, report, active, at=None):
    """A hold whose scope is the action `stop` ends every lane it covers.

    AUT-1's register gates an *action* as well as a lane or a ticket, so a hold
    on `stop` is the operator saying "nothing runs": each lane the store still
    has a live session for goes through the same `stop.stop` and read-back as a
    cancel, and the tick's body carries what was proven. No hold, no stop.
    """
    import hold_eval
    hold = hold_eval.gating(active, action=STOP_ACTION)
    if hold is None:
        return None
    conn = governor.store().connection()
    lanes = sorted({one[0] for one in conn.execute(
        "SELECT DISTINCT lane FROM sessions WHERE lane IS NOT NULL "
        "AND state NOT IN ('closed', 'missing')").fetchall() if one[0]})
    results = [stop_lane(governor, lane, at=at,
                         why="hold %s" % getattr(hold, "hold_id", ""),
                         report=report)
               for lane in lanes]
    return {"hold": getattr(hold, "hold_id", None), "lanes": lanes,
            "stopped": [one["scope"] for one in results if one.get("stopped")],
            "not_proven": [one["scope"] for one in results
                           if not one.get("stopped")]}

# -- the anchor the governor posts -----------------------------------------
#: LED-1: the chain head is posted daily. The interval is the plan's, not a knob.
ANCHOR_INTERVAL_S = 24 * 3600
#: The lane an anchor incident is filed under: the chain is nobody's lane, and a
#: lane that gates writes would refuse the very page that reports it.
ANCHOR_LANE = "anchor"


def anchor_due(conn, at):
    """Is the chain head due? (one a day, from the anchor rows themselves)"""
    try:
        row = conn.execute("SELECT MAX(at) AS at FROM anchors").fetchone()
    except Exception as exc:                   # noqa: BLE001 - an unreadable table
        return True, "the anchor rows cannot be read (%s)" % (
            type(exc).__name__,)
    last = None if row is None else row["at"]
    if not last:
        return True, "no anchor is recorded"
    try:
        import clock
        age = clock.epoch(at) - clock.epoch(last)
    except Exception:                          # noqa: BLE001 - an unreadable time
        return True, "the last anchor's time cannot be read"
    if age < 0:
        return True, "the last anchor is %ss in the future" % int(-age)
    if age >= ANCHOR_INTERVAL_S:
        return True, "the last anchor is %ss old" % int(age)
    return False, "the last anchor is %ss old" % int(age)


def anchor(governor, at=None, report=None):
    """LED-1 R21/R22: the chain head, once a day, read back before it is posted.

    `anchor.post` reads every anchor comment of the issue, recomputes the chain
    up to the last head the tracker states and posts only when they agree; a
    mismatch withholds, and this call opens an incident for it, which the tick's
    own incident step pages once (the page goes by the incident's id, so a
    second tick on the same store says nothing more). Without `anchor_issue` and
    `anchor_author` there is no anchor: a comment by an account the governor
    cannot name is one another author could write.
    """
    issue = governor.config.get("anchor_issue")
    if not issue:
        return {"state": "not_configured"}
    author = governor.config.get("anchor_author")
    if not author:
        return {"state": "not_configured",
                "why": "no anchor_author: a chain head posted as an account the "
                       "governor cannot name is not its own"}
    at = at or governor.now()
    conn = governor.store().connection()
    due, why = anchor_due(conn, at)
    if not due:
        return {"state": "not_due", "why": why}
    import anchor as anchor_module
    try:
        posted = anchor_module.post(governor.store(), governor.tracker, issue,
                                    at=at, poster="governor", author=author,
                                    leases=governor.leases())
    except ifc.InterfaceRefused as exc:
        return {"state": "refused", "code": exc.code,
                "detail": (exc.detail or "")[:400], "why": why}
    body = {"state": posted.state, "anchor": posted.anchor_id,
            "seq": posted.seq, "head": posted.head, "why": why}
    if posted.state == "withheld":
        body["reason"] = posted.detail
        body["deviations"] = [list(one) for one in posted.deviations]
        body["incident"] = _anchor_incident(governor, issue, posted, at)
    return body


def _anchor_incident(governor, issue, posted, at):
    """One incident for a withheld anchor: the page the tick already knows."""
    import incidents_store
    store = governor.store()
    conn = store.connection()
    identifier = "anchor:%s:%s" % (issue, posted.anchor_id)
    target = "%s#%s" % (issue, posted.seq)
    rules = ["anchor_%s" % (one[0] if isinstance(one, (list, tuple)) and one
                            else "deviation") for one in (posted.deviations or ())]
    try:
        with store.unit(conn):
            row = incidents_store.open_incident(
                conn, identifier, ANCHOR_LANE, target,
                rules or ["anchor_deviation"], at=at)
    except Exception as exc:                   # noqa: BLE001 - one named fault
        return {"state": "refused", "code": getattr(exc, "code", None),
                "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
    return {"state": "open", "id": (row["id"] if row is not None else identifier)}


# -- the figures doctor reads ----------------------------------------------
#: The two reads only the governor can see; the tick states them in its snapshot
#: (`views.SOURCES`: `tracker_read`, `restriction_read`).
READ_FIGURES = ("tracker_read", "restriction_read")


def _event(governor, kind, at, payload):
    """One figure event, idempotent by kind and instant (a re-run writes none)."""
    import ledger as ledger_module
    store = governor.store()
    conn = store.connection()
    event_id = "figure:%s:%s" % (kind, at)
    if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
        return None
    store.append(conn, ifc.Event(
        event_id=event_id, kind="measurement", entity_type=kind, entity_id=at,
        at=at, actor="governor", actor_role="governor", payload=payload), 0)
    return event_id


def _status_events(conn, kind, limit=1):
    return conn.execute("SELECT at, payload FROM events WHERE entity_type=? "
                        "ORDER BY seq DESC LIMIT ?", (kind, int(limit))).fetchall()


def _restart(governor, report, at):
    """One event per process that starts ticking (OPS-1's restart count).

    The instance is the process's own identity (pid and creation time, 4.3a) and
    the tick states it in its record; a different one than the last tick's is a
    restart of the governor, and the payload says which starts were restarts so
    the count can be read either way. A tick of the same process writes none.
    """
    ident = ifc.ProcessIdentity.current()
    mine = "%s/%s" % (ident.pid, ident.created_at)
    if isinstance(report.env, dict):
        report.env["instance"] = mine
    conn = governor.store().connection()
    previous = conn.execute(
        "SELECT payload FROM events WHERE entity_type='tick' "
        "ORDER BY seq DESC LIMIT 1").fetchone()
    before = None
    if previous is not None:
        try:
            import json
            body = json.loads(previous["payload"] or "{}")
            before = body.get("instance") or (body.get("env") or {}).get(
                "instance")
        except ValueError:
            before = None
    if before == mine:
        return {"state": "same", "instance": mine}
    event = _event(governor, "governor_restart", at,
                   {"instance": mine, "previous": before,
                    "restart": before is not None})
    return {"state": "restarted" if before else "first", "instance": mine,
            "previous": before, "event": event}


def _rate_limits(governor, report, at):
    """One `code_host_429` event per provider failure this tick that was a 429.

    The only 429s this build can see are the provider's, read at a turn's end
    (`gov/reasons.py` records the class); views calls the figure "code-host 429
    replies", which is the same outbound channel's answer. A tick that saw none
    writes none, and the figure reads NOT_RECORDED rather than a false zero.
    """
    import json
    conn = governor.store().connection()
    written = []
    for row in conn.execute(
            "SELECT entity_id, payload FROM events WHERE entity_type=? "
            "AND at=? ORDER BY seq", ("wake_reason", at)).fetchall():
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or body.get("class") != "rate_limited":
            continue
        reason = str(body.get("reason_id") or row["entity_id"])
        event = _event(governor, "code_host_429", at,
                       {"reason": reason, "class": body.get("class"),
                        "source": "the turn's own failure record"})
        if event:
            written.append(reason)
    return {"written": written}


def usage_of(turn):
    """(input_tokens, output_tokens) the host reported for a turn, or (None, None).

    R18: the host's own numbers are recorded as reported; a turn whose record
    carries none is stored UNKNOWN, never as zero.
    """
    usage = getattr(turn, "usage", None)
    if usage is None and isinstance(turn, dict):
        usage = turn.get("usage")
    if not isinstance(usage, dict):
        return None, None

    def _one(name):
        value = usage.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)

    return _one("input_tokens"), _one("output_tokens")


def usage(governor, report, at=None):
    """Every lane's finished turn of this tick, as the host reported it (GOV-5).

    One row per turn and lane, idempotent by the turn's id (`report_key`); a
    host that reports no numbers writes an UNKNOWN row that says why. The rows
    are everyone's to read and nobody's to act on: no cap, no cost (R18).
    """
    import usage_log
    host = getattr(governor, "host", None)
    if host is None or not hasattr(host, "turns"):
        return {"state": "no_host"}
    conn = governor.store().connection()
    rows = list(conn.execute("SELECT sid, lane FROM sessions WHERE lane IS NOT "
                             "NULL AND state NOT IN ('closed', 'missing')"))
    if not rows:
        return {"state": "no_sessions"}
    written = []
    log = usage_log.UsageLog(governor.db)
    try:
        for row in rows:
            try:
                turns = list(host.turns(row["sid"]) or ())
            except Exception as exc:           # noqa: BLE001 - unreadable is named
                written.append({"lane": row["lane"], "state": "unreadable",
                                "why": "%s: %s" % (type(exc).__name__(),
                                                   str(exc)[:120])})
                continue
            if not turns:
                continue
            last = turns[-1]
            turn_id = str(getattr(last, "turn_id", None)
                          or (last.get("turn_id") if isinstance(last, dict) else "")
                          or "")
            if not turn_id:
                continue
            prompt, completion = usage_of(last)
            key = "turn:%s:%s" % (row["sid"], turn_id)
            try:
                if prompt is None and completion is None:
                    log.record_missing("lane", "the host reported no usage for "
                                       "the turn", session_id=row["sid"],
                                       lane=row["lane"], source=key)
                else:
                    log.record("lane", session_id=row["sid"], lane=row["lane"],
                               input_tokens=prompt, output_tokens=completion,
                               reported_at=at or governor.now(), source=key,
                               report_key=key)
            except Exception as exc:           # noqa: BLE001 - one named fault
                written.append({"lane": row["lane"], "state": "refused",
                                "why": "%s: %s" % (type(exc).__name__,
                                                   str(exc)[:120])})
                continue
            written.append({"lane": row["lane"], "turn": turn_id,
                            "state": "reported" if prompt is not None
                                     or completion is not None else "unknown"})
    finally:
        log.close()
    return {"state": "written", "rows": written}




def figures(governor, report, at=None):
    """The five figures' writers (OPS-1, 4.10), one call from the tick.

    `tracker_read` and `restriction_read` are the governor's own reads: the board
    and the settings, when this tick made them. `governor_restart` counts the
    processes that tick. `code_host_429` counts the rate-limited turn failures.
    `usage` is `usage()` above. Every one of them writes only what happened: a
    tick that read nothing writes nothing, and views says NOT_RECORDED.
    """
    at = at or (report.at if report is not None else governor.now())
    dispatch = (getattr(report, "dispatch", None) or {}) if report else {}
    out = {"at": at}
    board = dispatch.get("readiness")
    if isinstance(board, dict) and board.get("status"):
        ready = board.get("ready") or ()
        out["tracker_read"] = _event(governor, "tracker_read", at, {
            "status": board.get("status"), "reason": board.get("reason"),
            "digest": board.get("digest"), "ready": len(ready)})
    settings = dispatch.get("settings")
    if isinstance(settings, dict) and settings.get("state") in ("ok", "refused"):
        out["restriction_read"] = _event(governor, "restriction_read", at, {
            "state": settings.get("state"), "code": settings.get("code"),
            "counted": settings.get("counted"),
            "refs": settings.get("refs")})
    if report is not None:
        out["restart"] = _restart(governor, report, at)
    out["rate_limits"] = _rate_limits(governor, report, at)
    out["usage"] = usage(governor, report, at)
    return out
