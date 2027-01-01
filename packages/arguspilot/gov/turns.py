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
    once. Its id is `turn_check:<sid>:<turn>` and its entity is the lane; a tick
    that runs the scan twice writes nothing new. A turn whose facts could not be
    read is **not judged**: the tick writes an ask (`turn_ask:<sid>:<turn>`,
    BD-2), names it, and every later tick asks again until the facts can be read
    — then the ordinary answer is written, once. The turn's **effect** is the
    answer of `lane_state()` — the one place a tick decides a lane (GOV-2): a
    hold, an open dependency with or without a live watch, a question, a claim,
    empty text, or normal, first of those that holds, from the facts read in
    that tick (never from why an earlier tick decided anything).
  * **the effect** — `wake()` reads the records back and answers each one
    **once**, unless a wake reason with its own id already stands or the lane
    is held. Nothing is woken from a scan's return value, so a kill between the
    record and the wake loses nothing and a turn is never taken twice (the run
    that gave wakes `[1, 3, 3, 4]` took one turn's effect twice). A stall's
    hold (`stall:<sid>:<dep>`) stands while ITS dependency is open and falls by
    itself when it closes, with the lane's one "go on".

The streak is the lane's **consecutive** question turns up to and including the
one in hand, computed in one SQL pass over the ledger (islands of questions,
broken by a clean turn and by an owner's release of a hold). Past GOV-3's limit
(plan row 137, lesson 58) the lane is held and paged once; the owner's release
starts a new count. The dependency turns without progress are counted the same
way (`_dependency_streak`), with the same limit, so new children do not buy an
endless run of resumes.

Stdlib only, Python 3.10.
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import liveness  # noqa: E402

INTERFACE = "Turns"
TURN_ENTITY = "turn_check"
#: A turn whose judgement could not be read is **asked again**, not judged
#: (BD-2): the ask is its own note, `turn_ask:<sid>:<turn>`, so no `turn_check`
#: row stands for it and every tick reads the facts again until they can be read
#: — then the ordinary answer is written, once.
ASK_ENTITY = "turn_ask"
#: The text the host gives for one turn is read up to this many characters.
TEXT_BOUND = 4000
#: GOV-3's limit (plan row 137, lesson 58): two question turns are resumed, the
#: third is held and paged, and no fourth wake is recorded. The same number
#: bounds the dependency resumes without progress (`liveness.GOV3_LIMIT`).
GOV3_LIMIT = liveness.GOV3_LIMIT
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
def turn_end(governor, report=None, at=None, unjudged=None):
    """The lanes' last finished turns, recorded once each, then their wakes.

    `unjudged` names the lanes whose wake was written down and not settled yet
    (`dispatch.settle_wake_intents`): no turn of one is judged this tick (BD-3),
    so a wake that landed before a death still spends its watches before the
    scan decides whether the lane sleeps.
    """
    checked = scan(governor, report, at=at, unjudged=unjudged)
    woken = wake(governor, report, at=at)
    body = dict(checked)
    body["woken"] = woken
    if woken.get("sent") or woken.get("held"):
        body["state"] = "checked"
    return body


def scan(governor, report=None, at=None, unjudged=None):
    """The scan: one `turn_check` event per (session, turn), never a second.

    A lane in `unjudged` is left alone: its wake is written down and not settled
    (BD-3), and a judgement made before the settlement would read the store as
    if the wake had not been written down at all.
    """
    body = {"state": "not_due", "turns": []}
    if governor.host is None:
        return body
    unsettled = {str(one) for one in (unjudged or ())}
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
        if lane in unsettled:
            body.setdefault("unsettled", []).append(lane)
            continue
        sid = view.get("session_id")
        if not sid:
            continue
        try:
            one = _one_turn(governor, lane, sid, at, report)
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


def _one_turn(governor, lane, sid, at, report=None):
    """One session's last **ended** turn, scanned once (by turn id)."""
    host = governor.host
    record = host.session(sid)
    outcome = getattr(record, "last_turn_outcome", None)
    if outcome is None:
        return None
    turns = list(host.turns(sid) or ())
    # only an ENDED turn is judged: the host lists the running one beside the
    # ended ones, and a running turn is not an outcome (GOV-2's stall is a turn
    # that ENDED with a dependency open; AG-8)
    ended = [one for one in turns
             if isinstance(one, dict)
             and str(one.get("status") or "").lower() == "ended"]
    turn = ended[-1] if ended else None
    if not isinstance(turn, dict):
        return None
    turn_id = str(turn.get("turn_id") or turn.get("ordinal") or "")
    if not turn_id:
        return None
    # the record is asked first: a turn already recorded is never written twice,
    # whatever its text (the empty-text branch used to write before this check)
    if _already_checked(governor, sid, turn_id):
        return None
    # GOV-4: a turn a stop of this lane ended is the stop's own work, and the
    # record keeps that mark (and the kind of stop it was): the wake settles the
    # turn instead of telling the lane to go on, so the governor never undoes
    # its own stop (GAP-1)
    stopped = _stopped_by(governor, sid, turn, report)
    # a turn the provider failed is the retry rule's answer **before** any other
    # (GOV-3, RQ5-28): its growing wait in the same session, text or not,
    # dependency or not. The record carries the failure and the wake leaves it
    # to the retry (AG-1)
    try:
        import retry as retry_module
        failure = retry_module.failure_of(turn)
    except Exception:                          # noqa: BLE001 - no class, no claim
        retry_module, failure = None, None
    text, cut = _turn_text(turn)
    if failure is None and not text.strip():
        # a turn with no readable text is still an ended turn: its record says
        # so, and the one place decides it like any other (GOV-2)
        body = {"lane": lane, "sid": sid, "turn_id": turn_id,
                "text_sha256": None, "text_length": 0, "text_cut": 0,
                "claims": {}, "claims_state": "unknown",
                "language": {"halt": False, "notice": None},
                "state": "checked"}
        if stopped:
            body["stopped"] = stopped.get("event")
            body["stopped_kind"] = stopped.get("kind")
        answer = lane_state(governor, lane, sid,
                            turn={"kind": "unreadable"}, at=at)
        if answer.get("held_by"):
            body["held_by"] = str(answer["held_by"])
        effect = _effect(answer, sid, turn_id)
        if answer.get("state") == "unknown":
            # the facts this turn needs could not be read: it is asked again by
            # the next tick and not judged (BD-2)
            if effect is not None:
                body["effect"] = effect
            _record_ask(governor, sid, turn_id, body, effect, at)
            return body
        if effect is not None:
            body["effect"] = effect
        _record_turn(governor, sid, turn_id, body, at)
        return body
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
    if stopped:
        body["stopped"] = stopped.get("event")
        body["stopped_kind"] = stopped.get("kind")
    # a turn the provider failed is answered by retry (one retry or a hold,
    # GOV-3): the record says so, and the turn sweep leaves it alone
    if failure:
        body["failure"] = {"class": retry_module.classify(failure),
                           "status": failure.get("status")}
        _record_turn(governor, sid, turn_id, body, at)
        return body
    lines = [one.strip() for one in str(text or "").splitlines() if one.strip()]
    counts = body.get("claims") or {}
    flagged = int(counts.get("flagged") or 0) \
        if body.get("claims_state") == "scanned" else 0
    kind = "counted" if flagged else (
        "question" if lines and lines[-1].endswith("?") else "normal")
    answer = lane_state(governor, lane, sid,
                        turn={"kind": kind, "counts": counts}, at=at)
    if answer.get("held_by"):
        body["held_by"] = str(answer["held_by"])
    effect = _effect(answer, sid, turn_id)
    if answer.get("state") == "unknown":
        # the facts this turn needs could not be read: it is asked again by the
        # next tick and not judged (BD-2)
        if effect is not None:
            body["effect"] = effect
        _record_ask(governor, sid, turn_id, body, effect, at)
        return body
    if effect is not None:
        body["effect"] = effect
    _record_turn(governor, sid, turn_id, body, at)
    return body


def _outcome(turn):
    """A turn's own outcome, in the host's words, lowercased (GOV-2, GOV-4).

    The turn's own `outcome` is the host's word for how it ended; a turn that
    carries none has its last step's, which the description holds for the same
    three words (`completed`, `interrupted`, `failed`).
    """
    if not isinstance(turn, dict):
        return ""
    said = str(turn.get("outcome") or "").strip().lower()
    if said:
        return said
    steps = [one for one in (turn.get("steps") or ()) if isinstance(one, dict)]
    return str(steps[-1].get("outcome") or "").strip().lower() if steps else ""


def _stopped_by(governor, sid, turn, report=None):
    """The stop episode this turn's end belongs to, or None (GOV-4, B).

    **A window, not an identity.** Whatever the sweep finds ended in a session a
    cancel named, while that episode is open or in the very tick that ends it,
    is the stop's: an unreadable first pass or a queued prompt that moved up
    changes nothing, and no turn or prompt has to be matched. A turn first seen
    ended in a **later** tick is an ordinary one — except that a cancel which
    **gave up** keeps the turn that was still running at its last pass, and that
    one is read by identity.

    A hold's stop owes the turn it cut one go-on (C), so it names that turn on
    its own pass and is read by identity, as before.
    """
    import upkeep
    ended = {(one.get("scope"), one.get("episode") or "")
             for one in (getattr(report, "stop_ends", None) or ())}
    found = upkeep.episodes(governor, sid)
    for one in found:
        if one.get("kind") != "cancel":
            continue
        if one.get("state") == "open" or (
                one.get("scope"), one.get("episode")) in ended:
            return {"event": one.get("event"), "kind": "cancel"}
        if one.get("state") == "given_up" and _was_named(one, sid, turn):
            return {"event": one.get("event"), "kind": "cancel"}
    if _outcome(turn) != "interrupted":
        return None
    for one in found:
        if one.get("kind") == "hold" and _was_named(one, sid, turn):
            return {"event": one.get("event"), "kind": "hold"}
    return None


def _was_named(point, sid, turn):
    """Was this turn (or its prompt) the work the stop found running? (GOV-4)"""
    named = [one for one in (point.get("active") or ())
             if str(one.get("sid")) == str(sid)]
    if not named:
        return False
    turn_id = str((turn or {}).get("turn_id") or "")
    prompts = set(_turn_prompts(turn))
    for one in named:
        if one.get("turn") and turn_id and str(one["turn"]) == turn_id:
            return True
        if one.get("prompt") and str(one["prompt"]) in prompts:
            return True
    return False


def _turn_prompts(turn):
    """The prompt ids a turn was given, from the messages it carries (GOV-4)."""
    out = set()
    for item in (turn or {}).get("items") or ():
        if not isinstance(item, dict):
            continue
        for one in item.get("prompt_ids") or ():
            if one:
                out.add(str(one))
    return out


def _record_turn(governor, sid, turn_id, body, at):
    """The turn's own record, one per (session, turn), at the lane's entity."""
    store = governor.store()
    conn = store.connection()
    store.append(conn, ifc.Event(
        event_id="turn_check:%s:%s" % (sid, turn_id), kind="decision",
        entity_type=TURN_ENTITY, entity_id=sid, at=_clock(governor, at),
        actor="governor", actor_role="governor",
        payload=dict(body, at=_clock(governor, at))),
        store.current_revision(conn, TURN_ENTITY, sid))


def _record_ask(governor, sid, turn_id, body, effect, at):
    """The turn was asked and could not be judged: a note, not a judgement.

    It is another entity on purpose: `records` and `_already_checked` read
    `turn_check` only, so an ask neither answers the turn nor breaks the
    question islands, and the tick that finds the facts readable writes the
    turn's one judgement then (BD-2). Written once: the same ask twice is the
    same event id and the same note.
    """
    store = governor.store()
    conn = store.connection()
    why = (effect or {}).get("why") or body.get("why") \
        or "the turn's facts cannot be read"
    payload = dict(body, why=why, at=_clock(governor, at))
    try:
        store.append(conn, ifc.Event(
            event_id="turn_ask:%s:%s" % (sid, turn_id), kind="note",
            entity_type=ASK_ENTITY, entity_id=sid, at=_clock(governor, at),
            actor="governor", actor_role="governor", payload=payload),
            store.current_revision(conn, ASK_ENTITY, sid))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise
    return payload


def asks(conn):
    """Every turn whose facts could not be read, latest per (session, turn)."""
    latest = {}
    for row in conn.execute("SELECT payload FROM events WHERE entity_type=? "
                            "ORDER BY seq", (ASK_ENTITY,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict):
            latest[(str(body.get("sid")), str(body.get("turn_id")))] = body
    return list(latest.values())


def _named_asks(governor, conn):
    """The turns asked and not judged yet: named in this tick's answer (BD-2).

    A turn whose facts became readable was judged by the scan of this tick and
    is not named here any more.
    """
    out = []
    for body in asks(conn):
        sid, turn_id = body.get("sid"), body.get("turn_id")
        if not sid or not turn_id:
            continue
        if _already_checked(governor, sid, turn_id):
            continue
        out.append({"lane": body.get("lane"), "turn": str(turn_id),
                    "code": ifc.ADAPTER_UNKNOWN,
                    "why": body.get("why")
                    or "the turn's facts cannot be read"})
    return out


def lane_state(governor, lane, sid, turn=None, at=None):
    """The one place (GOV-2): this lane's state, from facts read in this tick.

    The facts are read fresh on every call, never carried from a reason's
    history: the standing holds, the open dependencies of every depth (child
    sessions and the living processes of the lane's leases), the newest watch of
    the lane's own open session, the dependencies its resume was spent on, and
    the dependency turns without progress before the one in hand.
    `liveness.state` is the order for the turn's own answer; a standing hold is
    this function's **first fact**: the record keeps that answer (its question
    and dependency streaks are the lane's), and `held_by` names the hold — a
    held lane wakes nothing, and the wake reads the mark.
    """
    import reasons
    conn = governor.store().connection()
    holds, holds_why = [], None
    try:
        holds = reasons.held(conn, lane)
    except Exception as exc:                   # noqa: BLE001 - unreadable is held
        holds_why = ("the lane's holds cannot be read (%s: %s); nothing is "
                     "resumed or woken" % (type(exc).__name__, str(exc)[:160]))
    dependencies, why = _open_dependencies(governor, sid)
    watch = _armed_watch(governor, lane, sid)
    resumed = _resumed_dependencies(governor, lane, sid) if dependencies else ()
    streak = _dependency_streak(conn, lane) if dependencies else 0
    answer = liveness.state(dependencies=dependencies, watch=watch,
                            resumed=resumed, streak=streak, turn=turn,
                            now=_epoch(governor, at))
    answer["holds"] = holds
    answer["dependencies"] = dependencies
    answer["watch"] = watch
    if holds:
        answer["held_by"] = str(holds[-1].get("reason_id") or "") or "a hold"
    elif holds_why:
        answer["held_by"] = holds_why
        answer["why"] = holds_why
    if why and not answer.get("why"):
        answer["why"] = why
    return answer


def _effect(answer, sid, turn_id):
    """The turn's recorded effect, from the one place's answer.

    A standing hold does not change the answer (the record keeps the turn's own
    question/dependency streak); `held_by` travels beside it, so the wake skips
    the turn and a released hold cannot make it a turn that ended well twice.
    """
    effect = _effect_of(answer, sid, turn_id)
    if effect is not None and answer.get("held_by"):
        effect["held_by"] = str(answer["held_by"])
    return effect


def _effect_of(answer, sid, turn_id):
    state = answer.get("state")
    if state == "unknown":
        return {"kind": "held", "code": ifc.ADAPTER_UNKNOWN, "reason_id": None,
                "why": answer.get("why")
                or "the lane's children cannot be read, so its completion "
                   "cannot be told (GOV-2 R23); nothing is resumed"}
    if state == "sleep":
        return {"kind": "watches", "reason_id": None,
                "dependencies": list(answer.get("dependencies") or ()),
                "watch_due": bool(answer.get("due"))}
    if state == "resume":
        dep = str(answer.get("dependency"))
        return {"kind": "resume", "reason_id": "dependency:%s:%s" % (sid, dep),
                "text": CHILD_STALL,
                "dependencies": list(answer.get("dependencies") or ())}
    if state == "stall":
        dep = str(answer.get("dependency"))
        return {"kind": "held", "code": ifc.POLICY_REFUSED,
                "reason_id": "stall:%s:%s" % (sid, dep),
                "why": answer.get("why") or "the dependency has not ended",
                "dependencies": list(answer.get("dependencies") or ())}
    if state == "question":
        # a question that ended with the dependency still open is still a
        # dependency turn for the lane's resume budget (it is no progress), so
        # the one-resume cap cannot be bought back with questions
        return {"kind": "resume", "reason_id": "question:%s:%s" % (sid, turn_id),
                "text": STANDING_ANSWER,
                "dependencies": list(answer.get("dependencies") or ()) or None}
    if state == "counted":
        return {"kind": "counted", "counts": dict(answer.get("counts") or {}),
                "reason_id": None}
    if state == "unreadable":
        return {"kind": "unreadable", "reason_id": None,
                "why": "the turn carries no readable text"}
    return None


def _epoch(governor, at):
    """The tick's time as epoch seconds, for `liveness`'s float rule."""
    import clock
    return clock.epoch(clock.now(at))


def _open_dependencies(governor, sid):
    """(the lane's open dependencies' ids, or None; the why when unreadable).

    An **open dependency** is what the data has, read fresh in this tick: a child
    session of this session at **any depth** that is not ended
    (`child_sessions.open_children`), and a process of the lane's leases — every
    lease of the session and of its child sessions, not only the one its row
    names now — recorded with its id **and** creation time, with the living
    descendants of a wrapper that exited (`leases()._children_alive`). None is
    UNKNOWN — the turn is held and named, never resumed on a guess (GOV-2 R23).
    """
    try:
        import child_sessions
        conn = governor.store().connection()
        rows = child_sessions.open_children(conn, sid)
        found = [str(one["sid"]) for one in rows]
        found.extend(_lease_children(governor, conn, sid))
        return list(dict.fromkeys(found)), None
    except Exception as exc:                   # noqa: BLE001 - unknown, named
        return None, ("the lane's children cannot be read (%s: %s), so its "
                      "completion cannot be told (GOV-2 R23)"
                      % (getattr(exc, "code", None) or type(exc).__name__,
                         str(exc)[:160]))


def _lane_leases(conn, sid):
    """Every session lease of this session's lane: its own and every rotation.

    A wake takes the lane a new lease and moves the session's row to it, so the
    row names one lease only. The leases of one lane are the session-kind leases
    under `<lane>/`: its own (`<lane>/<one key>`, the key holding no slash) and
    the leases of its child sessions (`<lane>/child/<...>` — the key the
    shipped `child` verb gives each child). A live process on a child session's
    own lease is the lane's dependency as much as one on its own (AG-5), so both
    kinds are read here and `_lease_children` answers for both.
    """
    row = conn.execute("SELECT lane, lease_id FROM sessions WHERE sid=?",
                       (sid,)).fetchone()
    if row is None:
        return []
    lane = str(row["lane"] or "")
    found = []
    if row["lease_id"]:
        found.append(str(row["lease_id"]))
    if lane:
        prefix = lane + "/"
        for one in conn.execute(
                "SELECT id, scope FROM leases WHERE kind='session' AND "
                "scope LIKE ?", (prefix + "%",)).fetchall():
            scope = str(one["scope"] or "")
            if not scope.startswith(prefix):
                continue
            key = scope[len(prefix):]
            if not key:
                continue
            if "/" in key and not key.startswith("child/"):
                continue
            if str(one["id"]) not in found:
                found.append(str(one["id"]))
    return found


def _lease_children(governor, conn, sid):
    """The living child processes recorded on every lease of the session (R23).

    The governor's own process and the host's are the launcher's
    (`upkeep.GOVERNOR_ROLES`), never a child; any other recorded role is a
    child, and it counts while it is alive. The identity is the id WITH its
    creation time, so a number another process holds now is not this child. A
    recorded process that exited is still an open dependency while a descendant
    lives (`_children_alive`): the wrapper's exit is not completion. An identity
    whose liveness cannot be read is raised: the turn is held and named.
    """
    import upkeep
    found, exited, seen = [], [], set()
    for lease_id in _lane_leases(conn, sid):
        for one in conn.execute(
                "SELECT pid, created_at, role FROM lease_processes "
                "WHERE lease_id=? ORDER BY pid", (lease_id,)).fetchall():
            role = str(one["role"] or "").strip().casefold()
            if role in upkeep.GOVERNOR_ROLES:
                continue
            pid = int(one["pid"])
            created = one["created_at"]
            if (pid, created) in seen:
                continue
            seen.add((pid, created))
            identity = ifc.ProcessIdentity(pid, created)
            state = governor.leases().liveness(identity)
            if state == "alive":
                found.append("pid:%d:%s" % (pid, created))
            elif state == "unreadable":
                raise TurnsRefused(
                    "children", ifc.ADAPTER_UNKNOWN,
                    "the process %d recorded on the lane's lease cannot be read, "
                    "so its completion cannot be told (GOV-2 R23)" % pid)
            else:
                exited.append(identity)
    for identity in exited:
        state, answer = governor.leases()._children_alive([identity])
        if state == "unreadable":
            raise TurnsRefused(
                "children", ifc.ADAPTER_UNKNOWN,
                "the process snapshot cannot be read, so a descendant of pid "
                "%d cannot be ruled out (GOV-2 R23)" % int(identity.pid))
        if state == "alive":
            found.append("pid:%d:%s" % (int(identity.pid), identity.created_at))
    return found


def _armed_watch(governor, lane, sid):
    """The lane's newest armed watch of this session as `liveness.Watch`, or None.

    A watch belongs to the session that armed it: a row naming another session
    is not this lane's (P-6). A watch that no longer counts — armed at or before
    this session's newest recorded wake — is not one either: the wake spent it,
    and that is derived here rather than read from the spend's own write, so a
    crash between the two changes nothing (BD-3). The newest remaining one is
    the one that decides — arming a watch replaces the older ones
    (`reasons.arm_watch`), and a store that still holds two answers with the
    latest. A deadline the row cannot read is `None` on the Watch: it counts as
    passed (`liveness.watch_due`) and the row's own name wakes the lane (GOV-2
    R24).
    """
    import clock
    import reasons
    try:
        conn = governor.store().connection()
        rows = [one for one in reasons.watches(conn, lane)
                if reasons.watch_belongs(one, sid)
                and reasons.watch_counts(conn, lane, one)]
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


#: The dependency turns without progress: one flag per turn whose effect was a
#: **dependency resume** (`dependency:<sid>:<dep>`), and nothing else: a watch
#: is a sleep, and a failed turn is the retry's, so neither spends the limit
#: (AG-3). The streak is the trailing run of them, broken by any other turn and
#: by a release of the lane's holds — the owner's new input or the governor's
#: own fall both let the lane go, and the limit begins anew there (AG-3).
DEPENDENCY_STREAK_SQL = """
WITH marks AS (
    SELECT seq, 0 AS d
      FROM events
     WHERE entity_type = 'wake_reason'
       AND entity_id = ?
       AND json_extract(payload, '$.state') = 'released'
    UNION ALL
    SELECT seq,
           CASE WHEN json_extract(payload, '$.effect.kind') = 'resume'
                     AND json_extract(payload, '$.effect.reason_id')
                         LIKE 'dependency:%'
                     AND json_extract(payload, '$.failure.class') IS NULL
                THEN 1 ELSE 0 END AS d
      FROM events
     WHERE entity_type = 'turn_check'
       AND json_extract(payload, '$.lane') = ?
),
islands AS (
    SELECT seq, d, SUM(1 - d) OVER (ORDER BY seq) AS island
      FROM marks
)
SELECT COALESCE(SUM(d), 0) AS streak FROM islands
 WHERE island = (SELECT MAX(island) FROM islands)
"""


def _dependency_streak(conn, lane):
    """The lane's dependency resumes without progress before the one in hand."""
    row = conn.execute(DEPENDENCY_STREAK_SQL,
                       (str(lane), str(lane))).fetchone()
    return int(row["streak"] or 0) if row is not None else 0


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
#: a release starts a new count and a clean turn does the same. A release row is
#: a mark for the islands only: `ended` keeps it out of the returned records — a
#: released hold is not an ended turn (the P-2 finding).
RECORDS_SQL = """
WITH marks AS (
    SELECT seq, id, entity_id AS lane, 0 AS q, 0 AS ended
      FROM events
     WHERE entity_type = 'wake_reason'
       AND json_extract(payload, '$.state') = 'released'
    UNION ALL
    SELECT seq, id, json_extract(payload, '$.lane') AS lane,
           CASE WHEN json_extract(payload, '$.effect.kind') = 'resume'
                     AND json_extract(payload, '$.effect.reason_id')
                         LIKE 'question:%' THEN 1
                ELSE 0 END AS q,
           1 AS ended
      FROM events
     WHERE entity_type = 'turn_check'
),
islands AS (
    SELECT seq, id, lane, q, ended,
           SUM(CASE WHEN q = 1 THEN 0 ELSE 1 END)
             OVER (PARTITION BY lane ORDER BY seq) AS island
      FROM marks
),
streaks AS (
    SELECT seq, id, lane, q, ended, island,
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
       json_extract(e.payload, '$.held_by') AS held_by,
       json_extract(e.payload, '$.stopped') AS stopped,
       json_extract(e.payload, '$.stopped_kind') AS stopped_kind,
       json_extract(e.payload, '$.effect.dependencies') AS dependencies,
       json_extract(e.payload, '$.failure.class') AS failure_class
  FROM streaks s
  JOIN events e ON e.id = s.id
 WHERE s.ended = 1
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
                    "held_by": row["held_by"],
                    "dependencies": row["dependencies"],
                    "failure": row["failure_class"],
                    "stopped": row["stopped"],
                    "stopped_kind": row["stopped_kind"],
                    "streak": int(row["streak"] or 0)})
    return out


def questions(conn):
    """Every question turn with its lane's streak at that point (one query)."""
    return [one for one in records(conn) if one["effect"] == "resume"]


#: GOV-2's word for a turn that ended and is not a stall: one prompt, once.
GO_ON = ("The lane's turn ended; the governor tells it to go on.")


def _dependency_of(reason_id, sid):
    """The dependency a stall's reason id names (`stall:<sid>:<dep>`)."""
    prefix = "stall:%s:" % (sid,)
    text = str(reason_id or "")
    return text[len(prefix):] if text.startswith(prefix) else None


def wake(governor, report=None, at=None):
    """One answer per ended turn, from the record and the facts read now.

    A record's effect decides what the lane is told, once:

    * a turn that ended while the lane was held carries the hold's own reason
      (`effect.held_by`): the hold is its answer, and it is not answered again;
    * a turn whose dependency is still open and was already resumed — no wake:
      the lane is held and paged once (`stall:<sid>:<dep>`), and the hold stands
      as long as that dependency is open; when it closes the hold falls and the
      lane is told to go on once (`dependency_done:<sid>:<dep>`), whether the
      hold still stood or a kill lost it;
    * a question turn inside GOV-3's limit — the standing answer, with the
      turn's own id (`question:<sid>:<turn>`), and nothing else;
    * a question turn past it — no wake at all: the lane is held and paged once;
    * a turn whose text could not be read — "go on", once, and named in the
      record (`effect: unreadable`);
    * every other ended turn - "go on", once (`turn:<sid>:<turn>`).

    A turn a **stop of this lane ended** — ended in a session a cancel names
    while that cancel was open or in the tick that ended it (`GOV-4`), or the
    turn a hold's stop cut — sends no prompt at all: an operator's stop settles
    its reason once and names it in `settled`, and a hold's stop records the one
    go-on it owes, which the dispatch holds back until the owner releases the
    hold (so a released hold's lane goes on exactly once). A turn that ended by
    itself in an ordinary tick, and a turn a later hand interrupted after the
    stop was over, are told to go on exactly as before.

    A turn with no record yet is **not** woken here: the scan runs before the
    dispatch, and a turn the scan has not seen gets nothing this tick. A record
    already answered — its reason id names a pending, used or held reason, for
    this turn or one before it — is not answered again; a released hold's turn
    is answered by its release, never delivered a second time.
    """
    import json
    import reasons
    conn = governor.store().connection()
    store = governor.store()
    answered = {}
    for row in conn.execute("SELECT payload FROM events WHERE entity_type=?",
                            (reasons.ENTITY,)).fetchall():
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or not body.get("reason_id"):
            continue
        answered.setdefault(str(body["reason_id"]), set()).add(
            body.get("turn_id"))
    sent, held, paged, unreadable, named = [], [], [], [], []
    settled = []
    deps_cache = {}

    def open_deps(sid):
        if sid not in deps_cache:
            deps_cache[sid] = _open_dependencies(governor, sid)
        return deps_cache[sid]

    def standing(lane):
        return {str(one.get("reason_id"))
                for one in reasons.held(conn, lane) if one.get("reason_id")}

    for one in records(conn):
        lane = one["lane"]
        sid = one["sid"]
        reason_id = one["reason_id"] or one["event_id"]
        effect = one.get("effect") or "go_on"
        if one.get("stopped"):
            # GOV-4: **no effect** of a turn a stop of this lane ended sends a
            # prompt — not the go-on, not a question's resume, not a
            # dependency's, not a failed turn's retry (X-15's defect 1). What
            # the stop owes the lane depends on what kind of stop it was.
            kind = str(one.get("stopped_kind") or "")
            if kind == "hold":
                # a hold's stop owes the work back: the lane sends nothing while
                # the hold stands, and one go-on for the turn it cut is sent
                # when the owner releases it (X-15's defect 3)
                owed = "turn:%s:%s" % (sid, one.get("turn_id"))
                if owed in answered:
                    continue
                reasons.record(store, conn, lane, "turn_ended", owed, GO_ON,
                               at=at,
                               detail="the hold that stopped the lane cut this "
                                      "turn off; the governor resumes it once")
                settled.append({"lane": lane, "reason_id": owed,
                                "turn": one.get("turn_id"),
                                "stop": one.get("stopped"), "owed": True})
                answered.setdefault(owed, set()).add(one.get("turn_id"))
                continue
            # an operator's stop leaves 0 tasks: the turn is settled by it,
            # once and named, and never sent after it — and so is the provider
            # retry the turn's own failure wrote, which carries its own reason
            # id (B: no provider retry, whatever identity the reason has)
            settle = [reason_id]
            if one.get("failure"):
                settle.append("provider:%s:%s" % (sid, one.get("turn_id")))
            for one_id in settle:
                if one_id in answered:
                    continue
                reasons.drop(store, conn, lane, one_id,
                             "the stop of the lane ended this turn (%s)"
                             % (one.get("stopped"),), at=at)
                settled.append({"lane": lane, "reason_id": one_id,
                                "turn": one.get("turn_id"),
                                "stop": one.get("stopped")})
                answered.setdefault(str(one_id), set()).add(one.get("turn_id"))
            continue
        if one.get("failure"):
            # the provider's failure is retry's answer (one retry, then a hold):
            # it is the first rule, before any stall, question or go-on the
            # turn's record might name (GOV-3, AG-1)
            continue
        if one.get("held_by"):
            # the lane was held when this turn ended. A stall or a question is
            # answered by the hold and is not answered again; a plain go-on (or
            # a counted claim) pends like any reason — the dispatch wakes
            # nothing while the hold stands, and the release makes it due (K2).
            if effect in ("resume", "watches", "held"):
                continue
        if effect == "held" and str(reason_id).startswith("stall:"):
            deps, why = open_deps(sid)
            if deps is None:
                named.append({"lane": lane, "turn": one.get("turn_id"),
                              "code": ifc.ADAPTER_UNKNOWN,
                              "why": why or "the lane's children cannot be read"})
                continue
            dep = _dependency_of(str(reason_id), sid)
            if dep is not None and not deps:
                # every dependency of the lane ended: the sleep the hold stood
                # for is over, and the lane is told to go on once (AG-13: one
                # dependency's close while others run is not that end)
                done_id = "dependency_done:%s:%s" % (sid, dep)
                if done_id in answered:
                    continue
                reasons.record(store, conn, lane, "turn_ended", done_id,
                               GO_ON, at=at,
                               detail="the dependency %r ended; the lane goes "
                                      "on" % (dep,))
                sent.append({"lane": lane, "reason_id": done_id,
                             "streak": one["streak"], "effect": "go_on"})
                answered.setdefault(done_id, set()).add(one.get("turn_id"))
                continue
            if str(reason_id) in standing(lane):
                continue
            old = answered.get(str(reason_id))
            if old and one.get("turn_id") is not None \
                    and one.get("turn_id") in old:
                # this turn's hold was made and a release named this turn: the
                # release answered it. A release that names no turn answers
                # nothing (AG-2), so the next turn is held again
                continue
            why = one.get("why") or "the turn's dependency has not ended"
            reasons.hold(store, conn, lane, reason_id, why, at=at,
                         extra={"turn_id": one.get("turn_id")})
            held.append({"lane": lane, "reason_id": reason_id, "why": why})
            paged.append(_page_stall(governor, report, lane, reason_id, at))
            answered.setdefault(str(reason_id), set()).add(one.get("turn_id"))
            continue
        if reason_id in answered:
            continue
        if effect == "watches":
            # GOV-2 R23: the turn sleeps until its watch's event; the watch's own
            # deadline (`reasons.collect` -> `liveness.watch_due`) is its wake
            continue
        if effect == "held":
            named.append({"lane": lane, "turn": one.get("turn_id"),
                          "code": ifc.ADAPTER_UNKNOWN,
                          "why": one.get("why") or "the turn's completion is "
                                                   "unknown"})
            continue
        if effect == "resume" and standing(lane):
            # a held lane asks nothing more of a question or a dependency turn
            continue
        if effect == "resume" and str(reason_id).startswith("question:") \
                and one["streak"] > GOV3_LIMIT:
            reasons.hold(store, conn, lane, reason_id,
                         "the lane ended %d turns in a row on a question "
                         "(GOV-3's limit is %d)" % (one["streak"], GOV3_LIMIT),
                         at=at, extra={"turn_id": one.get("turn_id")})
            held.append({"lane": lane, "reason_id": reason_id,
                         "streak": one["streak"]})
            paged.append(_page_limit(governor, report, lane, one["streak"], at))
            answered.setdefault(str(reason_id), set()).add(one.get("turn_id"))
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
    # a turn whose facts could not be read keeps its ask: it is asked again by
    # every tick until it can be judged, and named here until then (BD-2)
    named.extend(_named_asks(governor, conn))
    return {"state": "swept", "sent": sent, "held": held,
            "unreadable": unreadable, "named": named, "settled": settled,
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
