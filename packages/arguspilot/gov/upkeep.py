#!/usr/bin/env python3
"""upkeep — the governor's own housekeeping, one call from the tick each.

The checks a tick runs about its own house, kept in one place so `tick.py` and
`dispatch.py` carry a call line rather than the bodies:

  * **the stop it proves** (GOV-4, plan 138). A lane ends in `gov/stop.py` and
    nowhere else: the operator's `cancel` in the spool, and a hold whose scope is
    the action `stop`, both come through `stop_lane`, whose answer says what was
    proven stopped (every session of the tree read, idle, no queued prompt, no
    recorded process left, and no process carrying one of its session ids) and
    what was not. A stop that cannot be proven pages once (`stop_unproven`), and
    the page's key carries the reason, so the same unproven stop is one page and
    a new one is a new page.
  * **the anchor it posts** (LED-1 R21/R22, plan 130) — package 3.
  * **the usage it records** (GOV-5 R18, plan 140) — package 4.
  * **the figures `doctor` reads** (OPS-1, plan 194) — package 4.

Nothing here writes a store row of its own: the sessions and the processes come
from `control.db`, the stop goes through `gov/stop.py`, the page through the
tick's own page path.

Stdlib only, Python 3.10.
"""
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import child_sessions  # noqa: E402
import lease_store  # noqa: E402
import stop as stop_module  # noqa: E402

INTERFACE = "Upkeep"
#: A session that is over: nothing of it is left to stop (its children are still
#: followed — the tree is walked by `parent_sid`, not by state). One list with
#: child_sessions' own list: one list for every "is it still open" question
#: (S4-O31's liveness node pins it; the lease store's own two-state list stays
#: its own, core/lease_store.py:984, for the move's question).
ENDED = child_sessions.END_STATES
#: The action a hold's scope names when the hold ends a lane (GOV-4 through
#: AUT-1's register: a hold on an action gates that action for every lane).
STOP_ACTION = "stop"
#: One stop's own bounds: the read-back is looped, never slept through.
STOP_POLL_S = 0.2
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
def tree(conn, scope, also=()):
    """Every session `scope` names (a lane or a sprint) and its descendants.

    `also` is what an episode already named (GOV-4, #2): the walk starts from the
    live roots and grows by `parent_sid`, so a child whose parent ended is not
    found from it any more — a session once named is watched to the episode's
    end. A session the store no longer holds is carried as gone: the host still
    answers for it, or says it is gone, which is quiet.
    """
    rows = [dict(one) for one in conn.execute(
        "SELECT sid, parent_sid, name, lane, sprint, lease_id, state "
        "FROM sessions").fetchall()]
    chosen = {one["sid"] for one in rows
              if one["sid"] and (one.get("lane") == scope
                                 or one.get("sprint") == scope)
              and one.get("state") not in ENDED}
    chosen.update(str(one) for one in also or () if one)
    grown = True
    while grown:
        grown = False
        for one in rows:
            if one["sid"] in chosen or not one["sid"]:
                continue
            if one.get("parent_sid") in chosen:
                chosen.add(one["sid"])
                grown = True
    held = {one["sid"] for one in rows}
    return [one for one in rows if one["sid"] in chosen] + [
        {"sid": sid, "parent_sid": None, "name": None, "lane": None,
         "sprint": None, "lease_id": None, "state": "gone"}
        for sid in sorted(chosen - held)]


#: The roles a `lease_processes` row carries when the governor recorded itself
#: or the host its lane runs in: a start records its own process with no role,
#: and the host's with `host`. Neither is handed to the killer: the governor
#: never kills itself, and never kills the host (GOV-4: a lane's stop is the
#: host's cancel and a read-back).
GOVERNOR_ROLES = ("", "governor", "host")


def recorded(conn, sessions):
    """The processes a launcher recorded on the tree's session leases, if any.

    No shipped code writes a lane's processes to its session lease today:
    `LeaseStore.add_process` is called only by `core/definitional.py` for a
    measurement, and a start records the **governor's own** process on the
    lane's lease. So this is "the tree a launcher recorded, if one did; today
    none does" — the read-back watches such rows when a launcher records them,
    and the stop ends them, and with none recorded the read-back is the host's
    own answer (activity and queue), which is what GOV-4 was accepted on.
    """
    return started(conn, sessions)


def started(conn, sessions):
    """The tree's recorded processes, with the governor's own rows left out.

    The governor is left out by a **recorded fact**, never by pid: a row whose
    role is empty or `governor` is the governor's own (the lease carries the
    identity of the tick that started the lane, and that tick may still be
    alive — an overlapping or hung tick, a console that called the start — so
    killing by pid would end the governor). A row any other role names is a tree
    a launcher recorded, and only such rows are handed to the killer.
    """
    lease_ids = [one.get("lease_id") for one in (sessions or ())
                 if one.get("lease_id")]
    if not lease_ids:
        return []
    placeholders = ",".join("?" for _ in lease_ids)
    rows = conn.execute(
        "SELECT pid, created_at, role FROM lease_processes WHERE lease_id IN "
        "(%s)" % placeholders, tuple(lease_ids)).fetchall()
    out, seen = [], set()
    for row in rows:
        role = str(row["role"] or "").strip().casefold()
        if role in GOVERNOR_ROLES:
            continue
        pid = int(row["pid"])
        created = row["created_at"]
        if (pid, created) in seen:
            continue
        seen.add((pid, created))
        out.append(ifc.ProcessIdentity(pid, created))
    return out


def exempt(conn, sessions):
    """The pids a stop never counts, whatever their environment says (GOV-4).

    The rows a launcher recorded on the tree's leases with a governor or host
    role (`GOVERNOR_ROLES`): the governor's own process — the tick that started
    the lane may be alive, or an overlapping one — and the host that runs the
    lane's session. Neither is a lane's work, so neither may be read as it.
    `stop.carrying` adds this process and the ancestors of both by itself.
    """
    lease_ids = [one.get("lease_id") for one in (sessions or ())
                 if one.get("lease_id")]
    if not lease_ids:
        return ()
    placeholders = ",".join("?" for _ in lease_ids)
    rows = conn.execute(
        "SELECT pid, role FROM lease_processes WHERE lease_id IN (%s)"
        % placeholders, tuple(lease_ids)).fetchall()
    return sorted({int(row["pid"]) for row in rows
                   if str(row["role"] or "").strip().casefold()
                   in GOVERNOR_ROLES})


def _plain(value):
    """A read-back as JSON-able data (the spool answer is a file)."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(one) for one in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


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


def _process_note(observed):
    if observed:
        return ("the processes a launcher recorded on the lane's lease are read "
                "back by pid and creation time")
    return ("no shipped code records a lane's tree on its session lease today: "
            "the read-back is the host's own (activity and queue) and every "
            "process carrying one of the tree's session ids")


# -- the stop that goes on ------------------------------------------------
#: GOV-4's read-back is a loop, not a moment: a turn may need seconds to end
#: its abort. The tick takes one pass per tick and never waits; the step the
#: pass took says how far the stop has got (abort, then cancel, then the tree).
STOP_ENTITY = "stop"
#: The row that says one **episode's** cause ended: its own entity, keyed
#: `scope@at`, so the scope's pass stream (`stop`) is never read as closed by a
#: closure of an episode that is already over.
STOP_CAUSE_ENTITY = "stop_cause"
#: The steps a stop takes, in their order — the stop's own list (`gov/stop.py`'s
#: `STEPS`), one per tick: abort the queue, then cancel, then the tree.
STOP_STEPS = stop_module.STEPS
#: Passes before a stop is given up: one per step, and then one page.
STOP_LIMIT = len(STOP_STEPS)
#: GOV-4's own wait between the read-back's passes (): a stop's
#: passes are one per tick (the governor's interval, 30 s by default) and never
#: closer to the last than this, however fast a tick is asked to run.
STOP_GOV4_WAIT_S = 2.0


def _stop_event(governor, scope, at, body, suffix):
    """One stop episode's own row: the ledger is where a stop lives.

    The id carries the **episode**: a cancel and a hold on one scope are two
    stops, and two rows that shared a key would make the second write find the
    first and return, so one of the two would never be recorded (D).
    """
    store = governor.store()
    conn = store.connection()
    event_id = "stop:%s:%s:%s:%s" % (scope, body.get("episode") or "", at, suffix)
    if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
        return None
    store.append(conn, ifc.Event(
        event_id=event_id, kind="state", entity_type=STOP_ENTITY,
        entity_id=str(scope), at=at, actor="governor",
        actor_role="governor", payload=body),
        store.current_revision(conn, STOP_ENTITY, str(scope)))
    return event_id


def stop_state(conn, scope, episode=None):
    """The newest stop row of one episode of a scope, as data, or None.

    The episode is part of the question: a scope's rows are its episodes' passes,
    so the newest row of a scope says nothing about another episode on it (D).
    `episode=None` asks the scope's newest row whatever its episode, which is
    only what a caller that knows no episode yet can ask.
    """
    import json
    sql = ("SELECT id, seq, at, payload FROM events WHERE entity_type=? AND "
           "entity_id=?")
    marks = [STOP_ENTITY, str(scope)]
    if episode is not None:
        sql += " AND COALESCE(json_extract(payload, '$.episode'), '')=?"
        marks.append(str(episode))
    row = conn.execute(sql + " ORDER BY seq DESC LIMIT 1",
                       tuple(marks)).fetchone()
    if row is None:
        return None
    try:
        body = json.loads(row["payload"] or "{}")
    except ValueError:
        body = {}
    body = dict(body if isinstance(body, dict) else {})
    body["event"] = row["id"]
    body["seq"] = int(row["seq"])
    body.setdefault("at", row["at"])
    return body


def episodes(governor, sid):
    """Every stop episode that named this session, its own newest row (GOV-4).

    **One episode is one stop.** An operator's `cancel:<request>` and a hold's
    `hold:<id>` are two episodes even on one scope, and the newest row of each is
    read here: neither hides the other, and each is carried to its own end (D).
    The row's own ledger `seq` is the order it is read by, never a clock.

    The naming test asks **any** row of the episode, never only the row the state
    is read from: an episode that ever named a session is that session's, carried
    by its newest row (a pass that finds a shrunken tree names none, and a row
    that names none must not hide the episode). The beginning is the ledger `seq`
    of the episode's first row, looked up — never the previous pass (`E`). A
    malformed row raises: a read that cannot tell what a stop named is held and
    named by its caller.
    """
    import json
    conn = governor.store().connection()
    rows = conn.execute(
        "SELECT MAX(e.seq) AS seq, e.entity_id AS scope, e.id, e.at, e.payload, "
        "COALESCE(json_extract(e.payload, '$.episode'), '') AS episode "
        "FROM events e WHERE e.entity_type=? AND EXISTS ("
        "SELECT 1 FROM events n WHERE n.entity_type=e.entity_type "
        "AND n.entity_id=e.entity_id AND COALESCE(json_extract(n.payload, "
        "'$.episode'), '')=COALESCE(json_extract(e.payload, '$.episode'), '') "
        "AND EXISTS (SELECT 1 FROM json_each(json_extract(n.payload, "
        "'$.sessions_named')) AS one WHERE one.value=?)) "
        "GROUP BY e.entity_id, episode ORDER BY e.seq",
        (STOP_ENTITY, str(sid))).fetchall()
    out = []
    for row in rows:
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        episode = str(row["episode"] or "")
        out.append({
            "seq": int(row["seq"]), "event": row["id"], "at": row["at"],
            "scope": row["scope"], "episode": episode,
            "kind": ("cancel" if episode.startswith("cancel:") else
                     "hold" if episode.startswith("hold:") else "stop"),
            "state": body.get("state"),
            "opened": _began(conn, row["scope"], episode),
            "sessions": [str(one) for one in (body.get("sessions_named") or ())
                         if one],
            "active": [one for one in (body.get("active") or ())
                       if isinstance(one, dict)]})
    return out


def _began(conn, scope, episode):
    """The ledger `seq` of an episode's first row: its beginning (GOV-4, E)."""
    row = conn.execute(
        "SELECT MIN(seq) AS seq FROM events WHERE entity_type=? AND "
        "entity_id=? AND COALESCE(json_extract(payload, '$.episode'), '')=?",
        (STOP_ENTITY, str(scope), str(episode))).fetchone()
    return int((row["seq"] if row is not None else 0) or 0)


def _named_rows(conn, scope, episode):
    """Every session any row of this episode named, in the order they came."""
    import json
    out = []
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
            "AND COALESCE(json_extract(payload, '$.episode'), '')=?",
            (STOP_ENTITY, str(scope), str(episode))).fetchall():
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        named = body.get("sessions_named") if isinstance(body, dict) else ()
        out += [str(one) for one in named or ()
                if one and str(one) not in out]
    return out


def _watched_before(previous):
    """The processes an episode's last pass watched, as identities (GOV-4).

    A helper's child outlives its parents and is then under no recorded root, so
    the row carries it: by pid **and** creation time, never by number alone. It
    is watched and named, not ended: no launcher recorded it.
    """
    out = []
    for one in (previous or {}).get("processes_watched") or ():
        try:
            out.append(ifc.ProcessIdentity(int(one["pid"]), one["created_at"]))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def cancelled_start(governor, target):
    """Why a target's first start is the work its cancel ended, or None (GOV-4).

    A cancel of a lane that has no session yet ends the order waiting for it.
    The ticket it found in the lane starts again only on the owner's newer word:
    a directive or a published plan recorded after the cancel began. Another
    ticket of the same lane is not this cancel's.
    """
    import reasons
    conn = governor.store().connection()
    opened = 0
    for (scope, episode), body in _latest(conn).items():
        if scope == target.lane and episode.startswith("cancel:") \
                and target.tracker_ticket in (body.get("tickets") or ()):
            opened = max(opened, _began(conn, scope, episode))
    if not opened:
        return None
    inputs = [("directive", row["id"]) for row in
              governor.register().current_directives(target.tracker_ticket)]
    inputs += [("plan", row["id"]) for row in conn.execute(
        "SELECT id FROM plans WHERE ticket_key=? AND published_at IS NOT NULL",
        (target.tracker_ticket,))]
    if any((reasons._input_seq(conn, *one) or 0) > opened for one in inputs):
        return None
    return ("the lane was cancelled before it started, and the owner has "
            "written nothing for the ticket since")


def _before(conn, reason, opened):
    """Is this reason's work older than the episode's own beginning? (GOV-4)

    The stop's moment is the episode's **first** row (`_began`), so the owner's
    line or a plan written while it still runs is kept. An input's age is the row
    it came to be in (`gov/reasons.py::_input_seq`), else the reason's own `seq`;
    a lane's **first** prompt is the start's order, which a stop covers whatever
    tick the governor notices it was never sent.
    """
    import reasons
    reason_id = str(reason.get("reason_id") or "")
    if reason_id.startswith("first:"):
        return True
    seq = None
    if reason_id.startswith("plan:"):
        seq = reasons._input_seq(conn, "plan", reason_id[len("plan:"):])
    elif reason_id.startswith("directive:"):
        seq = reasons._input_seq(conn, "directive",
                                 reason_id[len("directive:"):])
    if seq is None:
        seq = int(reason.get("seq") or 0)
    return seq <= int(opened or 0)


def drop_settled(governor, lanes, points, at=None):
    """What these cancels settle, dropped now: every reason older than theirs.

    An operator's stop leaves 0 tasks (GOV-4, B). The **stop** calls this at its
    own pass for every lane of the tree it named — target or not, idle or not,
    once (#5). A lane about to be woken asks it again for itself: the input read
    that materialises a reason runs at the send, and a reason it makes now cannot
    have been there at the pass. A **hold** settles nothing (C).
    """
    import reasons
    conn = governor.store().connection()
    dropped = []
    for point in points or ():
        for lane in lanes or ():
            for reason in reasons.pending(conn, lane):
                if not reason.get("reason_id") or not _before(
                        conn, reason, point.get("opened")):
                    continue
                reasons.drop(governor.store(), conn, lane, reason["reason_id"],
                             "a stop of the lane settled it (%s)"
                             % (point.get("event") or "a pass"), at=at)
                dropped.append({"lane": lane, "reason_id": reason["reason_id"]})
    return dropped


def stop_lane(governor, scope, at=None, why="", report=None, episode=None,
              passes=1):
    """One pass of a stop that goes on; the answer is what that pass proved.

    The first call opens the episode in the ledger (`stop` / the scope) and
    takes the first step; each later tick reads the open row and takes the next
    — abort the queue, then cancel, then the tree — because GOV-4's read-back is
    a loop and a tick does not wait. A pass that reads back quiet closes the
    episode with its proof; the pass after the last step gives it up
    (`given_up`) and pages once. A closed episode is not opened again for the
    same episode key (a hold's id, or the operator's request id), so a hold that
    stands does not stop the same lane every tick, and a governor killed between
    two passes finds the row and carries on.
    """
    conn = governor.store().connection()
    at = at or governor.now()
    episode = str(episode if episode is not None else (why or "stop"))
    previous = stop_state(conn, scope, episode)
    same = previous is not None
    if same and previous.get("state") in ("closed", "given_up"):
        return dict(previous, done=True)
    if same and previous.get("state") == "open":
        # one pass per tick and scope: the tick's own sweep and a hold's call
        # are one pass, and a pass is never closer to the last than GOV-4's
        # wait (a tick asked to run faster does not make the stop faster)
        if previous.get("at") == at:
            return dict(previous, state="open", skipped="advanced this tick")
        try:
            import host_log
            last = host_log.parse_time(str(previous.get("at") or ""))
            now = host_log.parse_time(str(at))
            if last is not None and now is not None and (now - last).                     total_seconds() < STOP_GOV4_WAIT_S:
                return dict(previous, state="open",
                            skipped="closer than GOV-4's wait")
        except Exception:                  # noqa: BLE001 - an unreadable time
            pass
    passes_done = int((previous or {}).get("passes") or 0) if same else 0
    tickets = sorted({str(one.get("tracker_ticket")) for one in
                      getattr(governor, "targets", None) or ()
                      if isinstance(one, dict) and one.get("lane") == str(scope)})
    # GOV-4 (#2): a later pass watches what any earlier row of the episode named,
    # with the tree it finds now: an episode closes only when every session it
    # ever named is quiet, never because its parent ended
    sessions = tree(conn, scope,
                    _named_rows(conn, scope, episode) if same else ())
    host = getattr(governor, "host", None)
    if not sessions:
        body = {"state": "closed", "scope": scope, "why": why,
                "episode": episode, "passes": passes_done, "stepped": None,
                "sessions_named": [], "tickets": tickets,
                "proven": {"quiet": True, "sessions": 0}, "failures": []}
        body["event"] = _stop_event(governor, scope, at, body, "closed")
        if episode.startswith("cancel:"):
            # nothing of this episode's tree is left to wait for, so its end is
            # this pass's; what stood before it in the scope's own lane is still
            # the stop's to settle (GOV-4, B)
            body["dropped"] = drop_settled(governor, [str(scope)], [{
                "event": body["event"],
                "opened": _began(conn, scope, episode)}], at=at)
        return body
    if host is None:
        failures = ["the governor has no session host to stop through"]
        body = {"state": "open", "scope": scope, "why": why,
                "episode": episode, "passes": passes_done,
                "sessions_named": [one["sid"] for one in sessions],
                "survivors": [{"kind": "nohost"}],
                "failures": failures, "proven": {"quiet": False}}
        body["event"] = _stop_event(governor, scope, at, body,
                                    "p%s" % passes_done)
        return _page_unproven(governor, scope, body, at, report)
    step = STOP_STEPS[min(passes_done, len(STOP_STEPS) - 1)]
    failures, aborted, readback, quiet, survivors = [], [], {}, False, []
    refusals = []
    try:
        # the tree the launcher recorded on the lane's lease: only a job that
        # exists is handed over (`stop()` reads an empty verdict list as "a job
        # kill was not confirmed")
        tree_now = started(conn, sessions)
        killer = (lambda ones=tuple(tree_now): [stop_module.end(one)
                                                for one in ones]
                  if ones else None)
        one = stop_module.stop(
            host, sessions, observed=recorded(conn, sessions)
            + _watched_before(previous if same else None),
            kill_started=killer if tree_now else None,
            steps=(step,), wait_seconds=0.0,
            deadline_s=STOP_DEADLINE_S,
            # never the governor's own tree, never the host that runs the lane:
            # their rows are exempt by role, their ancestors come with them
            exempt=exempt(conn, sessions),
            # the pass that ends the episode names what it found running then:
            # a cancel that gives up keeps the turn still running at its LAST
            # pass, and no other (B)
            naming=passes_done == 0 or passes_done + 1 >= STOP_LIMIT)
        quiet = bool(one.get("quiet"))
        failures = list(one.get("failures") or ())
        aborted = list(one.get("aborted") or ())
        readback = one.get("readback") or {}
        survivors = list(one.get("survivors") or ())
        refusals = list(one.get("abort_refusals") or ())
    except stop_module.StopRefused as exc:
        one = getattr(exc, "report", None) or {}
        failures = list(one.get("failures") or ()) or [
            str(exc.detail or exc.code)]
        aborted = list(one.get("aborted") or ())
        readback = one.get("readback") or {}
        survivors = list(one.get("survivors") or ())
        refusals = list(one.get("abort_refusals") or ())
    passes_done += 1
    # the work this pass found, and — when it did not name any — the work the
    # episode's own earlier pass named: the row carries what the episode took
    active = one.get("named")
    if active is None and same:
        active = previous.get("active")
    # a refusal from an earlier pass of this episode still stands while its
    # prompt is still in the queue, so the episode keeps it (`_page_text`)
    if same:
        this_pass = {(one.get("sid"), one.get("prompt_id"))
                     for one in refusals if isinstance(one, dict)}
        refusals = [one for one in (previous.get("abort_refusals") or ())
                    if isinstance(one, dict)
                    and (one.get("sid"), one.get("prompt_id")) not in this_pass] \
            + [one for one in refusals if isinstance(one, dict)]
    body = {"state": "open", "scope": scope,
            "why": why, "episode": episode, "passes": passes_done,
            "stepped": step, "sessions_named": [x["sid"] for x in sessions],
            "tickets": tickets,
            "aborted": [_plain(one) for one in aborted],
            "active": [_plain(one) for one in (active or ())],
            "readback": {sid: _plain(one) for sid, one in readback.items()},
            # the store's identities, as data: the spool's answer is a file, and
            # a ProcessIdentity is not JSON
            "processes_recorded": [_plain(one.as_dict())
                                   for one in recorded(conn, sessions)],
            "processes_watched": _plain(one.get("watched") or ()),
            # the session's own work ended by its id after the host's cancel,
            # and the number of processes whose environment nobody could read
            "processes_ended": _plain(one.get("processes_ended") or ()),
            "process_note": _process_note(recorded(conn, sessions)),
            # what still stands, as data: the page is built from these, never
            # from an exception's text (`_page_text`)
            "survivors": _plain(survivors),
            "abort_refusals": [_plain(one) for one in refusals],
            "failures": failures,
            "proven": _proven(one)}
    suffix = "p%s" % passes_done
    if quiet and not episode.startswith("cancel:"):
        body["state"], suffix = "closed", "closed"
    elif not quiet and passes_done >= STOP_LIMIT:
        body["state"], suffix = "given_up", "given_up"
    body["event"] = _stop_event(governor, scope, at, body, suffix)
    if episode.startswith("cancel:"):
        # GOV-4 (#5): the stop drops what it settled, at its own pass, in every
        # lane of the tree it named; a quiet cancel stays open with its proof on
        # the row and `settle_ends` writes its end after the turn sweep (#3)
        lanes = [str(scope)] + sorted(
            {str(one.get("lane")) for one in sessions if one.get("lane")}
            - {str(scope)})
        body["dropped"] = drop_settled(governor, lanes, [{
            "event": body["event"],
            "opened": _began(conn, scope, episode)}], at=at)
    if body["state"] == "given_up":
        return _page_unproven(governor, scope, body, at, report)
    return body


def settle_ends(governor, report=None, at=None):
    """The end of a cancel, written after its turns were swept and settled.

    GOV-4 (#3): a quiet pass leaves the episode open with its proof on the row,
    and the turn sweep settles its window while it is open. A governor that dies
    before this line finds the episode open and repeats the pass; one that dies
    after it finds nothing to send. A lane the sweep could not read keeps its
    episode open too: its cut turn is not settled yet.
    """
    at = at or governor.now()
    turns = getattr(report, "turns", None) or {}
    if turns.get("code"):
        return []                          # the sweep itself failed this tick
    unread = {one.get("lane") for one in turns.get("turns") or ()
              if one.get("state") == "refused"}
    lane_of = {row["sid"]: row["lane"] for row in governor.store().connection()
               .execute("SELECT sid, lane FROM sessions").fetchall()}
    ended = []
    for (scope, _episode), body in sorted(
            _latest(governor.store().connection()).items()):
        if body.get("state") != "open" \
                or not (body.get("proven") or {}).get("quiet") \
                or unread & {lane_of.get(sid)
                             for sid in body.get("sessions_named") or ()}:
            continue
        closed = dict(body, state="closed")
        closed.pop("skipped", None)
        closed["event"] = _stop_event(governor, scope, at, closed, "closed")
        ended.append(scope)
        stops = getattr(report, "stops", None)
        if isinstance(stops, dict):
            if scope in (stops.get("still_open") or ()):
                stops["still_open"].remove(scope)
            stops.setdefault("closed", []).append(scope)
    return ended


#: A page's text is a fixed length at most: a tracker is not a log, and its body
#: carries no path, no exception's text and no command line (`gov/pages.py`'s
#: rule). What does not fit is counted, never dropped silently.
PAGE_TEXT_MAX = 400
#: What a page may print as an id: letters, digits, `_` and `-`, one short word —
#: no dot, no backslash, no colon, no space, and a fixed length. A scope adds at
#: most one `/`. Anything else is not an id a page prints: an unsayable session
#: is "session 1", "session 2" …, an unsayable scope "a lane", an unsayable
#: prompt "a prompt".
ID_MAX = 64
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,%d}" % ID_MAX)
SCOPE_PATTERN = re.compile(
    r"[A-Za-z0-9_-]{1,%d}(?:/[A-Za-z0-9_-]{1,%d})?" % (ID_MAX, ID_MAX))


def _sayable(value, pattern=ID_PATTERN):
    """True when the value is a short word the pattern allows, whole."""
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _page_code(value):
    """A code the interfaces name, or "unnamed": no free text reaches a page."""
    return value if isinstance(value, str) and value in ifc.CODES else "unnamed"


def _page_number(value):
    """A pid, a root or a count a page may print: an integer, else "unknown"."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return "unknown"


def _page_abort_code(one):
    """A refused abort's code: the host's own number when it has one."""
    host_code = one.get("host_code")
    if isinstance(host_code, int) and not isinstance(host_code, bool):
        return str(host_code)
    return _page_code(one.get("code"))


def _page_survivor(one, names):
    """One survivor as a page names it: an id, an activity, a count, a pid, a
    code — `gov/stop.py`'s read-back facts, never `failures`' sentences."""
    kind = (one or {}).get("kind")

    def label(sid):
        if _sayable(sid):
            return sid
        key = ("session", str(sid))
        if key not in names:
            names[key] = "session %d" % (1 + len(names))
        return names[key]

    if kind == "session":
        activity = one.get("activity")
        if not (isinstance(activity, str)
                and activity in stop_module.ACTIVITY_WORDS):
            # a value the host's contract does not enumerate is not a word a
            # page prints — a list is unhashable, and a page never raises
            activity = "unknown"
        if one.get("why") == "queued":
            return "session %s: %s queued" % (label(one.get("sid")),
                                              _page_number(one.get("queued")))
        if one.get("why") == "active":
            return "session %s: a prompt is active" % (label(one.get("sid")),)
        return "session %s: activity %s" % (label(one.get("sid")), activity)
    if kind == "read":
        return "session %s: not read (%s)" % (label(one.get("sid")),
                                              _page_code(one.get("code")))
    if kind == "disagree":
        return "session %s: its two reads disagree" % (label(one.get("sid")),)
    if kind == "process":
        return "process %s: running" % (_page_number(one.get("pid")),)
    if kind == "unreadable":
        return ("process %s: running and its creation time cannot be read"
                % (_page_number(one.get("pid")),))
    if kind == "descendant":
        return "process %s: alive under %s" % (_page_number(one.get("pid")),
                                               _page_number(one.get("root")))
    if kind == "env_session":
        return ("process %s: carries a session id of the tree"
                % (_page_number(one.get("pid")),))
    if kind == "env_unreadable":
        return ("%s processes: their environment could not be read"
                % (_page_number(one.get("count")),))
    if kind == "abort":
        prompt = (one.get("prompt_id") if _sayable(one.get("prompt_id"))
                  else "a prompt")
        return "session %s: the abort of %s was refused (%s)" % (
            label(one.get("sid")), prompt, _page_abort_code(one))
    if kind == "table":
        return "the process table could not be read"
    if kind == "job":
        return "a job kill was not confirmed"
    if kind == "nohost":
        return "the governor has no session host to stop through"
    return "a survivor whose kind cannot be read"


def _page_text(scope, body):
    """The page's one sentence: what still stands, capped, with the rest counted.

    Every value is a number, a word one shipped list names, or a short id; the
    scope is printed only when it fits, else "a lane". The cap is the whole
    text's, the first phrase included.
    """
    facts = [one for one in (body.get("survivors") or ())
             if isinstance(one, dict)]
    names = {}
    phrases = [_page_survivor(one, names) for one in facts]
    # a refusal from an earlier pass is named while its prompt is still queued
    standing = {}
    for one in facts:
        if one.get("kind") == "session":
            standing.setdefault(one.get("sid"), set()).update(
                one.get("prompt_ids") or ())
    for one in body.get("abort_refusals") or ():
        if not isinstance(one, dict):
            continue
        if one.get("prompt_id") not in standing.get(one.get("sid"), ()):
            continue
        phrase = _page_survivor(dict(one, kind="abort"), names)
        if phrase not in phrases:
            phrases.append(phrase)
    if not phrases:
        phrases = ["the read-back is not quiet"]
    head = "The governor could not prove that %s stopped: " % (
        scope if _sayable(scope, SCOPE_PATTERN) else "a lane",)
    kept = []
    for index, one in enumerate(phrases):
        rest = len(phrases) - index - 1
        candidate = head + "; ".join(kept + [one])
        if rest:
            candidate += "; and %d more" % rest
        if len(candidate) > PAGE_TEXT_MAX:
            if not kept:
                # even the first phrase does not fit: it is cut, and every
                # phrase after it is counted — a phrase with nothing after it
                # claims nothing (`rest` is the loop's own count)
                tail = "; and %d more" % rest if rest else ""
                room = max(0, PAGE_TEXT_MAX - len(head) - len(tail))
                return (head + one[:room] + tail)[:PAGE_TEXT_MAX]
            return (head + "; ".join(kept)
                    + "; and %d more" % (len(phrases) - len(kept)))
        kept.append(one)
    return (head + "; ".join(kept))[:PAGE_TEXT_MAX]


def _page_digest(scope, body):
    """One episode's condition: the scope and the episode, never the text."""
    import pages as pages_module
    return pages_module.digest_of([("scope", scope),
                                   ("episode", body.get("episode") or "stop")])


def _page_unproven(governor, scope, body, at, report):
    """One page per unproven stop and its reason (LED-4's key discipline).

    The key is the **episode** (the hold's id, the operator's request id), never
    the text of the moment: a page that is refused and tried again, and a cause
    whose survivors changed between two ticks, are still one page — and a new
    stop of the same lane is another episode and another page.
    """
    import pages as pages_module
    place = report if report is not None else _Note()
    entry = governor._page("stop_unproven", _page_digest(scope, body),
                           _page_text(scope, body), place, at=at)
    body["page"] = entry
    if report is not None and isinstance(entry, dict):
        report.pages.append(entry)
    return body


def _page_stood(governor, scope, body):
    """Has any occurrence of this episode's page a receipt? (no write, no condition)

    The receipt is the page. A condition that closed and came back stands at its
    next occurrence (`pages.key_for`), and the receipt under that key is this
    episode's page: asking only for the first occurrence would leave an episode
    whose page the tracker already has open for ever.
    """
    import pages as pages_module
    return pages_module.posted_any(
        governor.store().connection(), "stop_unproven",
        _page_digest(scope, body)) is not None


# -- the operator's cancel --------------------------------------------------
def cancel(governor, report=None, at=None):
    """The spool verb `cancel`: open the stop it names, and answer the pass.

    `ops.cancel` writes the request; the governor is the only applier, so the
    answer in the spool is the operator's receipt: the sessions it named, what
    this pass proved, and where the stop lives (`stop` / the scope) while it is
    still open. A cancel that names no lane and no ticket is refused here, never
    applied to a guess.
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
                         report=report,
                         episode="cancel:%s" % request.request_id)
        body["verb"] = "cancel"
        body["request_id"] = request.request_id
        return body
    return handler


def _unproven_episodes(conn):
    """Every given-up episode this build wrote, oldest first.

    A row this build wrote carries `survivors`; a row an older build wrote is
    left exactly as it is — no page, no condition, no closure. The scan is per
    **episode**, not per a scope's latest row: a later stop of the same lane does
    not take an earlier episode's owed page with it.
    """
    import json
    out = []
    for row in conn.execute(
            "SELECT id, entity_id, at, payload FROM events WHERE entity_type=? "
            "AND kind='state' ORDER BY seq", (STOP_ENTITY,)).fetchall():
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or body.get("state") != "given_up":
            continue
        if "survivors" not in body:
            continue
        out.append({"event": row["id"], "scope": row["entity_id"],
                    "at": row["at"], "body": body})
    return out


def _closed_causes(conn):
    """The `scope@at` keys of the episodes whose cause already ended."""
    return {row["entity_id"] for row in conn.execute(
        "SELECT entity_id FROM events WHERE entity_type=? AND kind='state'",
        (STOP_CAUSE_ENTITY,)).fetchall()}


def _episode_key(one):
    """One episode's own key: its scope, its episode and its row's moment (D)."""
    body = one.get("body") if isinstance(one.get("body"), dict) else one
    return "%s@%s@%s" % (one["scope"], body.get("episode") or "", one["at"])


#: The survivors nobody could read: a failed session read, a process (or a
#: process table) that cannot be identified. An episode held open by one of
#: these is the sweep's own fault, and is named once a tick.
UNREAD_KINDS = ("read", "unreadable", "unreadable_row", "table",
                "env_unreadable")


def _standing_fault(one, standing):
    """One episode's fault when what holds it open is something nobody could read.

    A failed read and an unidentifiable process keep the episode open, and that
    is the sweep's fault, not the episode's: the code the interfaces close the
    list on (the read's own when it has one), the episode, and the ledger's own
    sentence for each such fact. What else stands — a busy turn, a queue — is
    the episode's, and is not a fault.
    """
    facts = [fact for fact in standing or ()
             if isinstance(fact, dict) and fact.get("kind") in UNREAD_KINDS]
    if not facts:
        return None
    code = next((fact.get("code") for fact in facts
                 if fact.get("code") in ifc.CODES), None) or ifc.ADAPTER_UNKNOWN
    return {"scope": one["scope"],
            "episode": one["body"].get("episode"),
            "code": code,
            "detail": "; ".join(
                stop_module.describe(fact) for fact in facts)[:300]}


def _latest(conn):
    """Every stop episode's newest row, keyed `(scope, episode)` (GOV-4, D)."""
    import json
    out = {}
    for row in conn.execute(
            "SELECT entity_id, payload FROM events WHERE entity_type=? "
            "ORDER BY seq", (STOP_ENTITY,)).fetchall():
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict):
            out[(row["entity_id"], str(body.get("episode") or ""))] = body
    return out


def _cause_standing(body, reads, table, scans=None):
    """What the row named still stands, as `stop.read_tree`'s facts; `[]` is quiet.

    The pass's own read-back over the row's own list: the sessions it named and
    the processes it recorded — a recorded root's children with it, and a
    process whose creation time cannot be read counted as alive. A failed read
    and an unreadable process table are survivors too, never quiet. A process
    carrying one of the sessions it named answers the same question the stop
    asked, so an owed page ends when the last one of those is gone. A session of
    the lane the row did not name is not this cause: new work of the lane does
    not hold an old episode open. Nothing here kills, aborts or cancels.

    `reads` is the tick's own answers and `table` its process table: one read
    serves every episode that names the same session or the same table.
    """
    watched = {}
    for one in (list(body.get("processes_recorded") or ())
                + list(body.get("processes_watched") or ())):
        try:
            identity = ifc.ProcessIdentity(int((one or {}).get("pid")),
                                           (one or {}).get("created_at"))
        except (TypeError, ValueError, AttributeError):
            return [{"kind": "unreadable_row"}]
        watched[identity.pid] = identity
    named = body.get("sessions_named") or ()
    # the same read the stop took: one table a tick, and one scan per set of
    # session ids — `scans` is this tick's own, so two episodes that name the
    # same sessions are one read (`Reads` above is the same bargain)
    key = frozenset(str(one) for one in named if one)
    carried = None
    if table is not None:
        if scans is not None and key in scans:
            carried = scans[key]
        else:
            carried = stop_module.carrying(named, table=table)
            if scans is not None:
                scans[key] = carried
    return stop_module.read_tree(reads, named, watched, None, table,
                                 carried=carried)


def _close_cause(governor, one, at):
    """One episode's cause ended: its own row, and the condition follows.

    The row is the **episode's** (`stop_cause`, keyed `scope@episode@at`), never
    the scope's: `stop` rows are a scope's episodes' passes, and a closure
    written there would be read as the next episode's state.
    """
    store = governor.store()
    conn = store.connection()
    key = _episode_key(one)
    event_id = "stop_cause:%s:closed" % (key,)
    if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
        return {"entity": key, "event": None}
    store.append(conn, ifc.Event(
        event_id=event_id, kind="state", entity_type=STOP_CAUSE_ENTITY,
        entity_id=key, at=at, actor="governor", actor_role="governor",
        payload={"state": "closed", "scope": one["scope"],
                 "episode": one["body"].get("episode"), "at": at,
                 "why": "the cause the row named ended"}),
        store.current_revision(conn, STOP_CAUSE_ENTITY, key))
    return {"entity": key, "event": event_id}


def _owed_unread(governor, scope, body, at, report):
    """A page this tick could not ask for: its condition is not cured by it.

    An episode owes its page until it stands. When a fault stops the tick from
    building it, the condition it stands for was not read this tick, so it is a
    **blind** reading and the ordinary clear step must leave it open (B3,
    `gov/pages.py`): otherwise the next tick opens the next occurrence and the
    same episode is paged twice.
    """
    import pages as pages_module
    opened = pages_module.open_condition(
        governor.store(), governor.store().connection(), "stop_unproven",
        _page_digest(scope, body), at=at)
    if report is not None and opened["entity"] not in report.conditions_blind:
        report.conditions_blind.append(opened["entity"])


def stops(governor, report=None, at=None):
    """Every open stop takes its next pass; every given-up episode owes its page.

    A pass is a step; a page is a **delivery**. A stop that gave up is not
    advanced again — its steps are done — and its page is still owed: asked for
    every tick (the store answers with it once it stands, so one episode is one
    page and a refused delivery is retried until it stands). Once it stands, only
    what that row named is read back — no kill, no abort, no cancel: while
    something of it still stands the condition stays open, and when all of it is
    quiet or gone the episode gets its closed row and the condition closes by the
    ordinary clear step.

    Each owed episode is its own: a fault in one — a page the writer cannot
    build, a read that failed, a process nobody can identify — is named in
    `faults` and the sweep goes on with the next, so one episode's fault never
    costs another its owed page.

    Known and accepted: new work in the same session keeps the old episode's
    condition open until the session is quiet once.
    """
    at = at or governor.now()
    conn = governor.store().connection()
    # per **episode**, not per scope: a cancel and a hold on one lane are two
    # stops, and each is carried to its own end (D)
    latest = _latest(conn)
    open_now = sorted(key for key, body in latest.items()
                      if body.get("state") == "open")
    advanced, asked = [], set()
    for scope, episode in open_now:
        body = latest[(scope, episode)]
        one = stop_lane(governor, scope, at=at, report=report,
                        why=body.get("why") or "", episode=episode)
        advanced.append(one)
        if one.get("state") == "given_up":
            # this tick's own pass has just asked for this episode's page: one
            # attempt a tick, never two — the run's own record, not the clock
            asked.add(_episode_key(dict(one, at=at)))
    closed = _closed_causes(conn)
    causes_closed, faults = [], []
    # an episode whose cause already ended is done, and one this tick's pass has
    # just paged is not asked again
    owed = [one for one in _unproven_episodes(conn)
            if _episode_key(one) not in closed
            and _episode_key(one) not in asked]
    # one tick's reads, however many episodes name them: each session once, the
    # process table once
    reads = stop_module.Reads(getattr(governor, "host", None))
    table = lease_store._process_table() if owed else None
    scans = {}
    for one in owed:
        try:
            body = dict(one["body"])
            body.pop("page", None)
            if _page_stood(governor, one["scope"], body):
                standing = _cause_standing(one["body"], reads, table, scans)
                if not standing:
                    causes_closed.append(_close_cause(governor, one, at))
                    continue
                unread = _standing_fault(one, standing)
                if unread is not None:
                    faults.append(unread)
            advanced.append(_page_unproven(governor, one["scope"], body, at,
                                           report))
        except Exception as exc:               # noqa: BLE001 - this episode's
            faults.append({"scope": one["scope"],
                           "episode": one["body"].get("episode"),
                           "code": getattr(exc, "code", None)
                           or ifc.ADAPTER_UNKNOWN,
                           "detail": "%s: %s" % (type(exc).__name__,
                                                 str(exc)[:300])})
            _owed_unread(governor, one["scope"], one["body"], at, report)
    return {"open": len(open_now),
            "closed": [one["scope"] for one in advanced
                       if one.get("state") == "closed"],
            "given_up": [one["scope"] for one in advanced
                         if one.get("state") == "given_up"],
            "still_open": [one["scope"] for one in advanced
                           if one.get("state") == "open"],
            "causes_closed": causes_closed,
            "faults": faults}


# -- the hold that ends a lane ---------------------------------------------
def stop_held(governor, report, active, at=None):
    """A hold whose scope is the action `stop` ends every lane it covers.

    AUT-1's register gates an *action* as well as a lane or a ticket, so a hold
    on `stop` is the operator saying "nothing runs": each lane the store still
    has a live session for opens (or advances) one stop, and the tick's body
    names what was proved. The episode key is the hold's own id, so a proven
    stop is not done again while the hold stands.
    """
    import hold_eval
    hold = hold_eval.gating(active, action=STOP_ACTION)
    if hold is None:
        return None
    conn = governor.store().connection()
    marks = ", ".join("?" for _one in ENDED)
    lanes = sorted({one[0] for one in conn.execute(
        "SELECT DISTINCT lane FROM sessions WHERE lane IS NOT NULL "
        "AND parent_sid IS NULL "
        "AND state NOT IN (%s)" % marks, ENDED).fetchall() if one[0]})
    results = [stop_lane(governor, lane, at=at,
                         why="hold %s" % getattr(hold, "hold_id", ""),
                         report=report,
                         episode="hold:%s" % getattr(hold, "hold_id", ""))
               for lane in lanes]
    return {"hold": getattr(hold, "hold_id", None), "lanes": lanes,
            "stopped": [one["scope"] for one in results
                        if one.get("state") == "closed"],
            "not_proven": [one["scope"] for one in results
                           if one.get("state") != "closed"]}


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


def _event(governor, kind, at, payload, suffix=None):
    """One figure event, idempotent by its **fact**, not only by its instant.

    The id holds the kind, the instant and a digest of the payload (and the
    caller's suffix). Two different facts in one second — two ticks inside one
    second whose board changed, two restarts, two 429s — are two rows; a re-run
    of the same fact writes none. An id that held only the instant lost the
    second row on a fast machine, and the doctor's count under-reported it.
    """
    store = governor.store()
    conn = store.connection()
    import hashlib
    import json
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True,
                                       default=str).encode("utf-8")
                            ).hexdigest()[:12]
    event_id = "figure:%s:%s:%s" % (kind, at, digest)
    if suffix is not None:
        event_id = "%s:%s" % (event_id, suffix)
    if conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
        return None
    # the revision is the entity's own (kind, instant): a second fact at one
    # instant is a second event on the same row, and appending at 0 refused it
    store.append(conn, ifc.Event(
        event_id=event_id, kind="measurement", entity_type=kind, entity_id=at,
        at=at, actor="governor", actor_role="governor", payload=payload),
        store.current_revision(conn, kind, at))
    return event_id


def _status_events(conn, kind, limit=1):
    return conn.execute("SELECT at, payload FROM events WHERE entity_type=? "
                        "ORDER BY seq DESC LIMIT ?", (kind, int(limit))).fetchall()


def _restart(governor, report, at):
    """One event per governor process, and a restart event only for a restart.

    The instance is the process's own identity (pid and creation time, 4.3a) and
    the tick states it in its record. The first start a store sees is
    `governor_start`; a different instance than the last tick's is
    `governor_restart` — the figure's own name, and nothing that is not a
    restart is counted as one.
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
    if before is None:
        event = _event(governor, "governor_start", at, {"instance": mine})
        return {"state": "first", "instance": mine, "event": event}
    event = _event(governor, "governor_restart", at,
                   {"instance": mine, "previous": before})
    return {"state": "restarted", "instance": mine, "previous": before,
            "event": event}


def _anchor_state(governor, report, at):
    """Whether the anchor is configured, written **when it changes**.

    A chain nobody anchors is not a clean governor: `views` renders this as
    NOT_CONFIGURED, and the word comes from the store, not from a config read
    that a reader would have to repeat. The figure is a setting, not a tick's
    news: a daily fact read at 1440 ticks a day is written once, and the doctor
    reads the newest row.
    """
    issue = governor.config.get("anchor_issue")
    author = governor.config.get("anchor_author")
    state = "configured" if issue and author else "not_configured"
    why = None
    if not issue:
        why = "no anchor_issue: the chain head is posted nowhere"
    elif not author:
        why = ("no anchor_author: a chain head posted as an account the "
               "governor cannot name is not its own")
    body = {"state": state, "anchor_issue": issue, "why": why}
    conn = governor.store().connection()
    last = None
    try:
        row = conn.execute("SELECT payload FROM events WHERE "
                           "entity_type='anchor_state' ORDER BY seq DESC LIMIT 1"
                           ).fetchone()
        if row is not None:
            import json
            last = json.loads(row[0] or "{}")
    except Exception:                      # noqa: BLE001 - no reading, write it
        last = None
    if isinstance(last, dict) and last.get("state") == state and             last.get("anchor_issue") == issue:
        # one fact per change: a daily figure read at 1440 ticks a day is 1439
        # records that say the same thing (the doctor reads the newest)
        return {"state": "unchanged", "anchor_state": last}
    return {"state": "written", "anchor_state": body,
            "event": _event(governor, "anchor_state", at, body)}


def _rate_limits(governor, report, at):
    """One event per 429 the code host answered since the last tick, and one
    read per tick stating how many there were (zero included).

    The count is made where the reply is seen (`adapters._observe`, the wrapper
    around the code host's transport), never from a provider's failure: the
    platform's own status is the only source, and the wait it stated travels
    with it (a header is not in the answer, so the body's field or 'not
    stated' is what is recorded). The read row is OPS-1's "each with the time
    of the reading": a healthy tick that met no 429 states a reading of 0, and
    a store whose governor never took the count has neither row, so views reads
    NOT_RECORDED instead of a zero nobody wrote.
    """
    import adapters as adapters_module
    taken = adapters_module.take_rate_limits()
    written = []
    # the suffix is the fact's place in the store, not its place in this tick:
    # two ticks in one second each taking one 429 are two rows
    conn = governor.store().connection()
    base = int(conn.execute(
        "SELECT COUNT(*) FROM events WHERE entity_type='code_host_429'"
    ).fetchone()[0] or 0)
    for number, one in enumerate(taken):
        event = _event(governor, "code_host_429", at, {
            "retry_after_s": one.get("retry_after_s"),
            "retry_after_source": one.get("retry_after_source"),
            "at": one.get("at"), "url": one.get("url"),
            "source": "the code host's own 429 reply"}, suffix=base + number)
        if event:
            written.append(event)
    # OPS-1: the tick also states that it read the count, zero included. A
    # healthy install that met no 429 then has a reading with its own time, and
    # a store whose governor never took the count reads NOT_RECORDED instead of
    # a zero nobody wrote (a count of replies is still the rows above).
    read = _event(governor, "code_host_429_read", at,
                  {"count": len(taken), "at": at})
    return {"written": written, "read": read}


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
    marks = ", ".join("?" for _one in ENDED)
    rows = list(conn.execute("SELECT sid, lane FROM sessions WHERE parent_sid "
                             "IS NULL AND lane IS NOT "
                             "NULL AND state NOT IN (%s)" % marks, ENDED))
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
    `usage` is `usage()` above. A figure writes only what happened, with one
    exception on OPS-1's own word ("each with the time of the reading"): the
    code host's rate-limit count states its reading every tick, zero included;
    a tick that read nothing else writes nothing, and views says NOT_RECORDED.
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
    out["anchor"] = _anchor_state(governor, report, at)
    out["rate_limits"] = _rate_limits(governor, report, at)
    out["usage"] = usage(governor, report, at)
    return out
