#!/usr/bin/env python3
"""turns — a finished turn, scanned once; its wake derived from that record.

`docs/steps/S9.md` §v left the seam open: after each finished turn the governor
calls `standing_rules.render_turn(text, turn_id=<turn>)` and
`claim_detector.scan(text, <the turn's reads>)`, and keeps the two refusals in
the turn record. The text comes from the host, the **tail** is kept (a claim and
a question stand at the end of a turn), and only its digest, its length and the
cut are stored — never the text.

Two things live here, and they are told apart:

  * **the record** — `scan()` writes one `turn_check` event per (session, turn),
    once, whatever else happens. Its id is `turn_check:<sid>:<turn>` and its
    entity is the lane; a tick that runs the scan twice writes nothing new.
  * **the effect** — `wake()` reads the question events back and wakes each one
    **once**, unless a wake reason with its own id (`question:<sid>:<turn>`) or a
    hold already stands. Nothing is woken from a scan's return value, so a kill
    between the record and the wake loses nothing and a turn is never taken
    twice (the run that gave wakes `[1, 3, 3, 4]` took one turn's effect twice).

The streak is the lane's **consecutive** question turns up to and including the
one in hand, computed in one SQL pass over the ledger (islands of questions,
broken by a clean turn and by an owner's release of a hold). Past GOV-3's limit
(plan row 137, lesson 58) the lane is held and paged once; the owner's release
starts a new count.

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

INTERFACE = "Turns"
TURN_ENTITY = "turn_check"
#: The text the host gives for one turn is read up to this many characters.
TEXT_BOUND = 4000
#: GOV-3's limit (plan row 137, lesson 58): two question turns are resumed, the
#: third is held and paged, and no fourth wake is recorded.
GOV3_LIMIT = 2
#: GOV-2's standing answer for a turn that ends on a question: the lane decides
#: inside its own order, writes the decision down and goes on; an item that is
#: the owner's alone goes to the queue. Sent as a wake reason, once per turn.
STANDING_ANSWER = (
    "Decide inside your order and write the decision down, then go on. An item "
    "that is the owner's alone goes to the queue; do not ask it in the turn.")
#: GOV-2 R23's answer for a turn that ended with a child still open: the stall.
CHILD_STALL = (
    "Your turn ended while a child you started is still running. Check that "
    "child, then go on; the governor resumes you once for this child.")


class TurnsRefused(RuntimeError):
    """One typed refusal of the turn end; the tick records its code."""

    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError("%r is not a documented refusal code" % (code,))
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s" % (INTERFACE, call, code,
                                                  ": " + detail if detail else ""))


# -- one pass: the record, then the effect ---------------------------------
def turn_end(governor, report=None, at=None):
    """The lanes' last finished turns, recorded once each, then their wakes."""
    checked = scan(governor, report, at=at)
    woken = wake(governor, report, at=at)
    body = dict(checked)
    body["woken"] = woken
    if woken.get("sent") or woken.get("held"):
        body["state"] = "checked"
    return body


def scan(governor, report=None, at=None):
    """The scan: one `turn_check` event per (session, turn), never a second."""
    body = {"state": "not_due", "turns": []}
    if governor.host is None:
        return body
    # the lanes are read here, not from the dispatch's body: the scan runs
    # **before** the dispatch decides, so a turn's own record decides its answer
    import lane_view
    try:
        seen = lane_view.read(governor)
    except Exception as exc:                   # noqa: BLE001 - one named fault
        return {"state": "named", "turns": [], "code": ifc.ADAPTER_UNKNOWN,
                "why": "%s: %s" % (type(exc).__name__, str(exc)[:200])}
    lanes = {lane: one.as_dict() for lane, one in seen.items()}
    if not lanes:
        return body
    for lane, view in sorted(lanes.items()):
        if not isinstance(view, dict):
            continue
        sid = view.get("session_id")
        if not sid:
            continue
        try:
            one = _one_turn(governor, lane, sid, at)
        except Exception as exc:               # noqa: BLE001 - one lane's fault
            body["turns"].append({"lane": lane, "state": "refused",
                                  "code": getattr(exc, "code", None)
                                  or ifc.ADAPTER_UNKNOWN,
                                  "detail": "%s: %s" % (type(exc).__name__,
                                                        str(exc)[:200])})
            body["state"] = "named"
            continue
        if one is not None:
            body["turns"].append(one)
    if body["turns"]:
        body["state"] = "checked" if all(
            one.get("state") == "checked" for one in body["turns"]) else "named"
    return body


def _one_turn(governor, lane, sid, at):
    """One session's last finished turn, scanned once (by turn id)."""
    host = governor.host
    record = host.session(sid)
    outcome = getattr(record, "last_turn_outcome", None)
    if outcome is None:
        return None
    turns = list(host.turns(sid) or ())
    turn = turns[-1] if turns else None
    if not isinstance(turn, dict):
        return None
    turn_id = str(turn.get("turn_id") or turn.get("ordinal") or "")
    if not turn_id:
        return None
    text, cut = _turn_text(turn)
    if not text.strip():
        # a turn with no readable text is still an ended turn: its record says
        # so, and the lane is told to go on once (named, never guessed)
        body = {"lane": lane, "sid": sid, "turn_id": turn_id,
                "text_sha256": None, "text_length": 0, "text_cut": 0,
                "claims": {}, "claims_state": "unknown",
                "language": {"halt": False, "notice": None},
                "state": "checked",
                "effect": {"kind": "unreadable",
                            "why": "the turn carries no readable text"}}
        store = governor.store()
        conn = store.connection()
        store.append(conn, ifc.Event(
            event_id="turn_check:%s:%s" % (sid, turn_id), kind="decision",
            entity_type=TURN_ENTITY, entity_id=sid, at=_clock(governor, at),
            actor="governor", actor_role="governor",
            payload=dict(body, at=_clock(governor, at))),
            store.current_revision(conn, TURN_ENTITY, sid))
        return body
    if _already_checked(governor, sid, turn_id):
        return None
    import claim_detector
    import standing_rules
    import hashlib
    reads, why = _turn_reads(governor, sid)
    if reads is None:
        # GOV-2: no reading for this turn is UNKNOWN, not "every sentence is
        # unbacked"; a claim is only flagged against evidence that was read
        claims = {"state": "unknown", "why": why, "counts": {}}
    else:
        claims = claim_detector.scan(text, reads)
        claims["state"] = "scanned"
    target = standing_rules.target_for(governor, lane)
    rendered = standing_rules.render_turn(
        text, languages=standing_rules.languages_of(governor, target),
        turn_id=turn_id)
    halted = rendered != text
    body = {"lane": lane, "sid": sid, "turn_id": turn_id,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "text_length": len(text) + cut, "text_cut": cut,
            "claims": claims.get("counts") or {},
            "claims_state": claims.get("state"),
            "language": {"halt": bool(halted),
                         "notice": (rendered[:200] if halted else None)},
            "state": "checked"}
    # a turn the provider failed is answered by  (one retry or a
    # hold, GOV-3): the record says so, and the turn sweep leaves it alone
    try:
        import retry as retry_module
        failure = retry_module.failure_of(turn)
    except Exception:                          # noqa: BLE001 - no class, no claim
        failure = None
    if failure:
        body["failure"] = {"class": retry_module.classify(failure),
                           "status": failure.get("status")}
    dependencies, dependency_why = _open_dependencies(governor, sid)
    effect = turn_effect(body, text, dependencies=dependencies,
                         dependencies_why=dependency_why,
                         watch=_armed_watch(governor, lane),
                         resumed=_resumed_dependencies(governor, lane, sid),
                         now=_epoch(governor, at))
    if effect is not None:
        body["effect"] = effect
    store = governor.store()
    conn = store.connection()
    event_id = "turn_check:%s:%s" % (sid, turn_id)
    store.append(conn, ifc.Event(
        event_id=event_id, kind="decision", entity_type=TURN_ENTITY,
        entity_id=sid, at=_clock(governor, at), actor="governor",
        actor_role="governor", payload=dict(body, at=_clock(governor, at))),
        store.current_revision(conn, TURN_ENTITY, sid))
    return body


def _epoch(governor, at):
    """The tick's time as epoch seconds, for `liveness`'s float rule."""
    import clock
    return clock.epoch(clock.now(at))


def _open_dependencies(governor, sid):
    """(the lane's open dependencies' ids, or None; the why when unreadable).

    An **open dependency** is what the data has: a child session of this session
    that is not ended (`child_sessions.open_children`), and a child that lives
    as a process on the lane's lease (`lease_processes`, every role that is not
    the governor's or the host's) — the wrapper's exit is not completion for
    either. None is UNKNOWN — the turn is held and named, never resumed on a
    guess.
    """
    try:
        import child_sessions
        conn = governor.store().connection()
        rows = child_sessions.open_children(conn, sid)
        found = [str(one["sid"]) for one in rows]
        found.extend(_lease_children(governor, conn, sid))
        return found, None
    except Exception as exc:                   # noqa: BLE001 - unknown, named
        return None, ("the lane's children cannot be read (%s: %s), so its "
                      "completion cannot be told (GOV-2 R23)"
                      % (getattr(exc, "code", None) or type(exc).__name__,
                         str(exc)[:160]))


def _lease_children(governor, conn, sid):
    """The living child processes recorded on the lane's own lease (R23).

    The lane's lease is the one its session row names. The governor's own
    process and the host's are the launcher's (`upkeep.GOVERNOR_ROLES`), never a
    child; any other recorded role is a child, and it counts while it is alive.
    An identity whose liveness cannot be read is raised: the turn is held and
    named, never resumed on a guess.
    """
    import upkeep
    row = conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                       (sid,)).fetchone()
    lease_id = row["lease_id"] if row is not None else None
    if not lease_id:
        return []
    found = []
    for one in conn.execute(
            "SELECT pid, created_at, role FROM lease_processes WHERE lease_id=? "
            "ORDER BY pid", (lease_id,)).fetchall():
        role = str(one["role"] or "").strip().casefold()
        if role in upkeep.GOVERNOR_ROLES:
            continue
        identity = ifc.ProcessIdentity(int(one["pid"]), one["created_at"])
        state = governor.leases().liveness(identity)
        if state == "alive":
            found.append("pid:%d" % int(one["pid"]))
        elif state == "unreadable":
            raise TurnsRefused(
                "children", ifc.ADAPTER_UNKNOWN,
                "the process %d recorded on the lane's lease cannot be read, so "
                "its completion cannot be told (GOV-2 R23)" % int(one["pid"]))
    return found


def _armed_watch(governor, lane):
    """The lane's newest armed, unseen watch as `liveness.Watch`, or None.

    A deadline the row cannot read is `None` on the Watch: it counts as passed
    (`liveness.watch_due`) and the row's own name wakes the lane.
    """
    import clock
    import liveness
    import reasons
    try:
        rows = reasons.watches(governor.store().connection(), lane)
    except Exception:                          # noqa: BLE001 - no row, no watch
        return None
    if not rows:
        return None
    body = rows[-1]
    try:
        deadline = clock.epoch(body.get("deadline"))
    except Exception:                          # noqa: BLE001 - unusable row
        deadline = None
    return liveness.Watch(lane=lane, deadline=deadline,
                          event=body.get("event"), watcher_alive=False)


def _resumed_dependencies(governor, lane, sid):
    """The dependency ids this lane was already resumed for (one per dependency)."""
    import json
    import reasons
    prefix = "dependency:%s:" % sid
    found = set()
    try:
        rows = governor.store().connection().execute(
            "SELECT payload FROM events WHERE entity_type=? AND entity_id=?",
            (reasons.ENTITY, lane)).fetchall()
    except Exception:                          # noqa: BLE001 - the wake dedupes too
        return found
    for row in rows:
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        reason_id = str(body.get("reason_id") or "")
        if reason_id.startswith(prefix):
            found.add(reason_id[len(prefix):])
    return found


def turn_effect(body, text, *, dependencies=None, dependencies_why=None,
                watch=None, resumed=(), now=None):
    """What the plan orders for a turn the scan did not find clean.

    * **AUT-6** (line 166): unbacked completion vocabulary is **counted** — the
      counts live in the ledger record (and in `status`), and a page per turn is
      what this harness was built against. No page.
    * **GOV-2** (line 136): a turn that ends on a question left the work open,
      so the governor **resumes** the lane in the same session through the queue,
      with the lane's standing answer, once per turn; only after GOV-3's limit is
      the lane held and paged once.
    * **GOV-2 R23** (lines 136, 657): a turn that ended with an **open
      dependency** — the lane's children still open, `child_sessions`' own rows
      and a living child process on its lease — is a stall: without an armed
      watch it is resumed **once per dependency**; with a watch it **sleeps**
      until the event, and the watch's deadline wakes it. A dependency already
      resumed and still open is not resumed again: the lane is held and named
      once (GOV-3's limit, one resume). The wrapper's exit is not completion
      (`liveness.complete`), and a child list that cannot be read is `held` and
      named, never a resume on a guess.
    """
    sid = body.get("sid")
    turn_id = body.get("turn_id")
    claims = body.get("claims") or {}
    if body.get("claims_state") == "scanned" and int(claims.get("flagged") or 0):
        return {"kind": "counted",
                "counts": dict(claims),
                "reason_id": None}
    lines = [one.strip() for one in str(text or "").splitlines() if one.strip()]
    if lines and lines[-1].endswith("?"):
        return {"kind": "resume",
                "reason_id": "question:%s:%s" % (sid, turn_id),
                "text": STANDING_ANSWER}
    if dependencies is None:
        return {"kind": "held", "code": ifc.ADAPTER_UNKNOWN,
                "reason_id": None,
                "why": (dependencies_why
                        or "the lane's children cannot be read, so its "
                           "completion cannot be told (GOV-2 R23); nothing is "
                           "resumed")}
    import liveness
    open_deps = tuple(str(one) for one in dependencies or ())
    turn = liveness.Turn(lane=str(body.get("lane") or ""),
                         turn_id=str(turn_id or ""),
                         started_at=float(now or 0.0),
                         last_progress_at=float(now or 0.0),
                         state="ended", ended_at=float(now or 0.0),
                         open_dependencies=open_deps,
                         watch=watch, resumed=0)
    if liveness.complete(turn, list(open_deps)) is not False:
        return None
    if watch is not None and not watch.seen:
        late = liveness.watched_end(turn, float(now or 0.0)) if now else None
        return {"kind": "watches", "reason_id": None,
                "watch_due": late[0] if late else None,
                "watch_id": None}
    already = set(str(one) for one in (resumed or ()))
    fresh = [one for one in open_deps if one not in already]
    if not fresh:
        # one resume per dependency (GOV-3's limit): a child that never ends is
        # not resumed again; the lane is held and named once, for the owner
        return {"kind": "held", "code": ifc.POLICY_REFUSED,
                "reason_id": "stall:%s:%s" % (sid, sorted(open_deps)[0]),
                "why": ("the child %r this turn still depends on was resumed "
                        "once and has not ended (GOV-3's limit: one resume per "
                        "dependency); the lane is held for the owner"
                        % (sorted(open_deps)[0],))}
    answer = liveness.resume(turn, float(now or 0.0))
    if answer is None:
        return None
    return {"kind": "resume",
            "reason_id": "dependency:%s:%s" % (sid, fresh[0]),
            "text": CHILD_STALL,
            "dependencies": list(open_deps)}


def _turn_text(turn):
    """The turn's own text, joined; the **tail** is kept (a claim and a question
    stand at the end of a turn) and the number of characters cut is reported."""
    parts = []
    for item in turn.get("items") or ():
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    text = "\n".join(parts)
    cut = max(0, len(text) - TEXT_BOUND)
    return text[cut:], cut


def _turn_reads(governor, sid):
    """The turn's reads, from the session's wire; (None, why) when unreadable."""
    import claim_detector
    import glob
    import json
    folder = os.path.join(governor.state, "ended")
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            marker = json.loads(open(path, encoding="utf-8").read())
        except (OSError, ValueError):
            continue
        if isinstance(marker, dict) and marker.get("sid") == sid \
                and isinstance(marker.get("log"), str):
            try:
                return claim_detector.reads_from_wire(marker["log"]), None
            except claim_detector.ClaimRefused as exc:
                return None, "the wire cannot be read: %s" % (exc.code,)
    return None, "the session's wire is not known here, so its reads are not read"


def _already_checked(governor, sid, turn_id):
    row = governor.store().connection().execute(
        "SELECT 1 FROM events WHERE entity_type=? AND entity_id=? AND id=?",
        (TURN_ENTITY, sid, "turn_check:%s:%s" % (sid, turn_id))).fetchone()
    return row is not None


def _clock(governor, at=None):
    import clock
    return clock.now(at if at is not None else governor.now())


# -- the sweep: the wake, derived from the record --------------------------
#: One query: every question turn with that lane's streak up to and including it.
#: The islands are broken by a clean turn and by an owner's release of a hold, so
#: a release starts a new count and a clean turn does the same.
RECORDS_SQL = """
WITH marks AS (
    SELECT seq, id, entity_id AS lane, 0 AS q
      FROM events
     WHERE entity_type = 'wake_reason'
       AND json_extract(payload, '$.state') = 'released'
    UNION ALL
    SELECT seq, id, json_extract(payload, '$.lane') AS lane,
           CASE WHEN json_extract(payload, '$.effect.kind') = 'resume'
                     AND json_extract(payload, '$.effect.reason_id')
                         LIKE 'question:%' THEN 1
                ELSE 0 END AS q
      FROM events
     WHERE entity_type = 'turn_check'
),
islands AS (
    SELECT seq, id, lane, q,
           SUM(CASE WHEN q = 1 THEN 0 ELSE 1 END)
             OVER (PARTITION BY lane ORDER BY seq) AS island
      FROM marks
),
streaks AS (
    SELECT seq, id, lane, q, island,
           SUM(q) OVER (PARTITION BY lane, island ORDER BY seq
                        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
             AS streak
      FROM islands
)
SELECT s.seq, s.id AS event_id, s.lane, s.streak,
       json_extract(e.payload, '$.sid') AS sid,
       json_extract(e.payload, '$.turn_id') AS turn_id,
       json_extract(e.payload, '$.effect.kind') AS effect,
       json_extract(e.payload, '$.effect.reason_id') AS effect_reason,
       json_extract(e.payload, '$.effect.text') AS effect_text,
       json_extract(e.payload, '$.effect.why') AS effect_why,
       json_extract(e.payload, '$.failure.class') AS failure_class
  FROM streaks s
  JOIN events e ON e.id = s.id
 ORDER BY s.seq
"""


def records(conn):
    """Every ended turn's record with its lane's question streak at that point."""
    try:
        rows = conn.execute(RECORDS_SQL).fetchall()
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        raise TurnsRefused("records", getattr(exc, "code", None)
                           or ifc.SCHEMA_REFUSED,
                           "the turn records cannot be read: %s: %s"
                           % (type(exc).__name__, str(exc)[:200])) from None
    out = []
    for row in rows:
        effect = row["effect"] if row["effect"] in ("resume", "counted",
                                                      "unreadable", "watches",
                                                      "held") else "go_on"
        sid, turn_id = row["sid"], row["turn_id"]
        recorded = row["effect_reason"]
        if recorded:
            reason_id = recorded
        elif effect == "resume" and sid and turn_id:
            reason_id = "question:%s:%s" % (sid, turn_id)
        elif sid and turn_id:
            reason_id = "turn:%s:%s" % (sid, turn_id)
        else:
            reason_id = None
        out.append({"event_id": row["event_id"], "lane": row["lane"],
                    "reason_id": reason_id, "sid": sid,
                    "turn_id": turn_id, "effect": effect,
                    "effect_text": row["effect_text"], "why": row["effect_why"],
                    "failure": row["failure_class"],
                    "streak": int(row["streak"] or 0)})
    return out


def questions(conn):
    """Every question turn with its lane's streak at that point (one query)."""
    return [one for one in records(conn) if one["effect"] == "resume"]


#: GOV-2's word for a turn that ended and is not a stall: one prompt, once.
GO_ON = ("The lane's turn ended; the governor tells it to go on.")


def wake(governor, report=None, at=None):
    """One answer per ended turn, decided from that turn's own record.

    A record's effect decides what the lane is told, once:

    * a question turn inside GOV-3's limit — the standing answer, with the
      turn's own id (`question:<sid>:<turn>`), and nothing else;
    * a question turn past it — no wake at all: the lane is held and paged once;
    * a turn whose dependency was already resumed once and still runs — no
      wake: the lane is held and paged once (`stall:<sid>:<dep>`), and a turn
      whose children cannot be read is named (`effect: held`, no reason);
    * a turn whose text could not be read — "go on", once, and named in the
      record (`effect: unreadable`);
    * every other ended turn - "go on", once (`turn:<sid>:<turn>`).

    A turn with no record yet is **not** woken here: the scan runs before the
    dispatch, and a turn the scan has not seen gets nothing this tick. A wake
    whose record stands is sent once, however many ticks pass (a kill between the
    record and the wake loses nothing), and a record that already has a wake
    reason in any state is not woken again.
    """
    import json
    import reasons
    conn = governor.store().connection()
    store = governor.store()
    known = set()
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type=?", (reasons.ENTITY,)).fetchall():
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("reason_id"):
            known.add(body["reason_id"])
    sent, held, paged, unreadable, named = [], [], [], [], []
    for one in records(conn):
        lane = one["lane"]
        reason_id = one["reason_id"] or one["event_id"]
        if reason_id in known:
            continue
        if one.get("effect") == "watches":
            # GOV-2 R23: the turn sleeps until its watch's event; the watch's own
            # deadline (`reasons.collect` -> `liveness.watch_due`) is its wake
            continue
        if one.get("effect") == "held":
            if str(one.get("reason_id") or "").startswith("stall:"):
                # a dependency already resumed and still open (GOV-2 R23,
                # GOV-3's limit): the lane is held and named once, for the owner
                why = one.get("why") or "the turn's dependency has not ended"
                reasons.hold(store, conn, lane, reason_id, why, at=at,
                             extra={"turn_id": one.get("turn_id")})
                held.append({"lane": lane, "reason_id": reason_id,
                             "why": why})
                paged.append(_page_stall(governor, report, lane, reason_id, at))
                continue
            named.append({"lane": lane, "turn": one.get("turn_id"),
                          "code": ifc.ADAPTER_UNKNOWN,
                          "why": one.get("why") or "the turn's completion is "
                                                   "unknown"})
            continue
        if reasons.held(conn, lane) and (
                one.get("failure") or one.get("effect") == "resume"):
            # a held lane asks nothing more of a failed or a question turn; a
            # turn that ended well is the one  releases the hold for,
            # so its own answer is not withheld
            continue
        if one.get("failure"):
            # the provider's failure is ' answer (retry once, then
            # hold): this sweep does not add a second wake for that turn
            continue
        effect = one.get("effect") or "go_on"
        if effect == "resume" and str(reason_id).startswith("question:") \
                and one["streak"] > GOV3_LIMIT:
            reasons.hold(store, conn, lane, reason_id,
                         "the lane ended %d turns in a row on a question "
                         "(GOV-3's limit is %d)" % (one["streak"], GOV3_LIMIT),
                         at=at)
            held.append({"lane": lane, "reason_id": reason_id,
                         "streak": one["streak"]})
            paged.append(_page_limit(governor, report, lane, one["streak"], at))
            continue
        if effect == "resume":
            text = one.get("effect_text") or STANDING_ANSWER
            detail = ("the turn ended on a question (GOV-2's resume)"
                      if str(reason_id).startswith("question:") else
                      "the turn ended with a child still open (GOV-2 R23)")
        else:
            text = GO_ON
            detail = "the turn ended; the governor tells it to go on"
        if effect == "unreadable":
            unreadable.append({"lane": lane, "turn": one.get("turn_id")})
        reasons.record(store, conn, lane, "turn_ended", reason_id, text, at=at,
                       detail=detail)
        sent.append({"lane": lane, "reason_id": reason_id,
                     "streak": one["streak"], "effect": effect})
    return {"state": "swept", "sent": sent, "held": held,
            "unreadable": unreadable, "named": named,
            "paged": [one for one in paged if one]}


def _page_limit(governor, report, lane, streak, at):
    """One page per lane and condition: the streak's own limit, said once."""
    import dispatch
    return dispatch.page_condition(
        governor, report, "turn_question_limit", [("lane", lane)],
        "The lane %r has ended %d turns in a row on a question; it is held for "
        "the owner (GOV-2, GOV-3)." % (lane, streak), at)


def _page_stall(governor, report, lane, reason_id, at):
    """One page per lane and dependency: the child that never ends, said once."""
    import dispatch
    return dispatch.page_condition(
        governor, report, "dependency_stall", [("lane", lane),
                                               ("reason", reason_id)],
        "The lane %r ended with a child it started still open after the one "
        "resume; it is held for the owner (GOV-2 R23, GOV-3's limit)."
        % (lane,), at)
