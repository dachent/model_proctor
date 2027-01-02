#!/usr/bin/env python3
"""reasons — why a lane is woken, recorded before the prompt (W6, GOV-2).

An idle lane is prompted **only** with a recorded reason, and one reason wakes
once. The four kinds the review names:

| kind | the fact it comes from | recorded by |
|---|---|---|
| `turn_ended` | the session's newest turn ended (`host.turns`) | `collect` |
| `watch_due` | an armed watch whose deadline has passed (`liveness.watch_due`) | `collect` |
| `new_input` | a directive or a published plan for the ticket, after the last wake | `collect` |
| `provider_error` | a classified retry that is due, or a GOV-3 limit passed | the caller that classified it |

A reason is one ledger event (`entity_type='wake_reason'`, `entity_id=<lane>`,
payload `{reason_id, kind, text, state, at}`), and its **id** is what the wake
carries: the prompt id is `gov-` and the digest of the reason's ledger identity
(`reason_prompt_id`, a fixed length whatever the reason is called), **written
into the row when the reason is recorded** and read from there ever after
(`prompt_id`). A row written before that release carries none and keeps the
formula it landed under (`legacy_prompt_id`), so an upgrade recognises the
prompt it already sent. A second attempt at the same reason is the same prompt
id and the host answers `40927` — it landed, it was not sent twice — and two
reasons never share one. The reason is `used` only after the prompt was
answered done; a prompt whose outcome is unknown keeps the reason pending and
the same prompt id, which is what "one reason wakes once" means under a lost
reply.

No reasoning here reads a clock of its own: every time comes from `clock.now`.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import liveness  # noqa: E402


INTERFACE = "Reasons"
ENTITY = "wake_reason"
WATCH = "watch"
WAKE = "wake"
KINDS = ("turn_ended", "watch_due", "new_input", "provider_error")
PENDING = "pending"
USED = "used"
DROPPED = "dropped"
#: A failure retried no further: the lane is held and the tick names it (GOV-2/3).
HELD = "held"
#: A hold that ended (K2): a later turn of the session ended well, or the
#: owner's/tracker's new input arrived. The latest state per reason is what
#: `held` reads, so the release is another note on the same reason.
RELEASED = "released"
#: The ticket states that start and wake nothing (W6).
QUIET_TICKET_STATES = ("DONE", "CANCELLED", "CANCELED", "BLOCKED", "CLOSED")


class ReasonRefused(RuntimeError):
    """A reason this module will not record or settle."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise ReasonRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
    return value


def _payloads(conn, entity, lane):
    out = []
    for row in conn.execute(
            "SELECT seq, payload FROM events WHERE entity_type=? AND "
            "entity_id=? ORDER BY seq", (entity, lane)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            body = {"state": "unreadable"}
        if isinstance(body, dict):
            body = dict(body, seq=row["seq"])
            out.append(body)
    return out


def _append(store, conn, entity, lane, event_id, kind, payload, at):
    revision = store.current_revision(conn, entity, lane)
    try:
        store.append(conn, ifc.Event(
            event_id=event_id, kind=kind, entity_type=entity, entity_id=lane,
            at=clock.now(at), payload=payload), revision)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.DUPLICATE_EVENT:
            return None
        raise
    return payload


def reason_prompt_id(lane, reason_id):
    """One prompt id per reason: `gov-` and the digest of its ledger identity.

    The identity is the reason's own **ledger row** — its entity's lane and its
    reason id, the row no two reasons share — so the id has a **fixed length**
    whatever the reason is called: a watch's name is not encoded into it, and a
    7,500-character name is the same 68 characters as a short one (BD-1). The
    digest is a pure function, so the same reason after a crash or a restore is
    the same id — the host answers `40927` and the text is never sent twice.
    """
    identity = "reason:%s:%s" % (lane, reason_id)
    return "gov-%s" % hashlib.sha256(identity.encode("utf-8")).hexdigest()


def legacy_prompt_id(reason_id):
    """The id a reason recorded before this release's row landed under (BD-1).

    It is the formula that release used: the reason's id made safe for a path
    segment, every run of unsafe characters folded to one `-`. A row without a
    stored `prompt_id` is from that release, and recomputing it with the digest
    would be a second prompt for a text the host already took.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(reason_id or ""))
    return "gov-%s" % (safe or "reason")


def prompt_id(lane, reason):
    """The prompt id this reason is woken under, read from its own row (BD-1).

    The id is written when the reason is recorded (`record`), never derived
    again from the reason's name: a row that carries one keeps it for ever, so
    a crash, a restore or an upgrade wakes the same prompt id. Only a row from
    before that release has none, and it keeps the old formula.
    """
    named = str((reason or {}).get("prompt_id") or "")
    if named:
        return named
    return legacy_prompt_id((reason or {}).get("reason_id"))


def record(store, conn, lane, kind, reason_id, text, *, at=None, detail="",
           prompt_id=None, due_at=None, extra=None):
    """Record one reason; the same reason twice is the same record, not a new one.

    `prompt_id` names the prompt this reason must be woken with when it is not
    the reason's own id — the first prompt of a lane carries the start's id
    (X1), so a lost reply under it is the same prompt and never a second one.
    Every other row carries `reason_prompt_id`'s digest, written **here**: the
    wake reads it back instead of deriving it again (BD-1).
    `due_at` is the wait a classified failure owes before its wake is due; the
    time lives on the row, so a restarted governor reads the same wait.
    """
    lane = _text(lane, "record", "lane")
    reason_id = _text(reason_id, "record", "reason id")
    if kind not in KINDS:
        raise ReasonRefused("record", ifc.REQUEST_INVALID,
                            "%r is not one of %s" % (kind, list(KINDS)))
    stamp = clock.now(at)
    body = {"reason_id": reason_id, "kind": kind,
            "text": str(text or ""), "state": PENDING, "at": stamp,
            "detail": str(detail or "")}
    body["prompt_id"] = str(prompt_id) if prompt_id \
        else reason_prompt_id(lane, reason_id)
    if due_at:
        body["due_at"] = clock.now(due_at)
    if extra:
        body.update(dict(extra))
    return _append(store, conn, ENTITY, lane,
                   "reason:%s:%s" % (lane, reason_id), "note", body, at)


def pending(conn, lane):
    """The lane's reasons that still wait for their wake, oldest first."""
    latest = {}
    for body in _payloads(conn, ENTITY, lane):
        latest[body.get("reason_id")] = body
    return [body for body in latest.values()
            if body.get("state") == PENDING and body.get("reason_id")]


def due(conn, lane, at=None):
    """The pending reasons whose wait has passed (`pending` plus the due time).

    A reason with no `due_at` is due at once; a wait not yet over is not a wake,
    so the governor sleeps the lane rather than prompting it early.
    """
    stamp = clock.now(at)
    return [body for body in pending(conn, lane)
            if not body.get("due_at") or str(body["due_at"]) <= stamp]


def hold(store, conn, lane, reason_id, why, *, at=None, extra=None):
    """A reason that can never be woken: the lane is held and the tick names it.

    The event's own id carries the entity's revision, so a hold made after an
    earlier one was released is a new row (the latest per reason id is what
    `held` reads); a repeated hold of a standing one is still one row.
    """
    body = {"reason_id": reason_id, "kind": "provider_error", "state": HELD,
            "why": str(why or ""), "at": clock.now(at)}
    if extra:
        body.update(dict(extra))
    revision = store.current_revision(conn, ENTITY, lane)
    return _append(store, conn, ENTITY, lane,
                   "reason:%s:%s:held:%d" % (lane, reason_id, revision), "note",
                   body, at)


def held(conn, lane):
    """The lane's held reasons, latest each (the tick reports them by name)."""
    latest = {}
    for body in _payloads(conn, ENTITY, lane):
        latest[body.get("reason_id")] = body
    return [body for body in latest.values() if body.get("state") == HELD]


def release(store, conn, lane, why, *, at=None, kind=None, only=None,
            turn_id=None):
    """End every hold the lane has, with the reason (K2); returns the released ids.

    A hold is not for ever: a later turn of the session that ended well, or the
    owner's or tracker's new input, ends it. The release is another note on the
    same reason id, so the latest state is `released` and `held` no longer
    answers with it — no fourth page type, no silent timeout. `only` narrows the
    release to the reason ids named: a hold a turn just made is not released by
    that same turn.

    A release says **which turn it answered** (`turn_id`): `turns.wake` skips a
    turn only when a release names that turn. A release that names none — the
    owner's input, which answers no turn — answers nothing (AG-2).
    """
    wanted = set(only) if only is not None else None
    released = []
    for body in held(conn, lane):
        if kind is not None and body.get("kind") != kind:
            continue
        if wanted is not None and body.get("reason_id") not in wanted:
            continue
        reason_id = body.get("reason_id")
        if not reason_id:
            continue
        revision = store.current_revision(conn, ENTITY, lane)
        note = {"reason_id": reason_id, "state": RELEASED, "why": str(why),
                "at": clock.now(at)}
        if turn_id is not None:
            note["turn_id"] = str(turn_id)
        _append(store, conn, ENTITY, lane,
                "reason:%s:%s:released:%d" % (lane, reason_id, revision),
                "note", note, at)
        released.append(reason_id)
    return released


def consume(store, conn, lane, reason_id, prompt_id, *, at=None):
    """Settle one reason: the prompt it named was answered done."""
    body = {"reason_id": reason_id, "state": USED, "prompt_id": prompt_id,
            "at": clock.now(at)}
    return _append(store, conn, ENTITY, lane,
                   "reason:%s:%s:used:%s" % (lane, reason_id, prompt_id),
                   "note", body, at)


def drop(store, conn, lane, reason_id, why, *, at=None):
    """A reason that can never be woken (the lane ended), named as dropped."""
    body = {"reason_id": reason_id, "state": DROPPED, "why": str(why or ""),
            "at": clock.now(at)}
    return _append(store, conn, ENTITY, lane,
                   "reason:%s:%s:dropped" % (lane, reason_id), "note", body, at)


def arm_watch(store, conn, lane, watch_id, deadline, *, at=None, event=None,
              sid=None):
    """One armed watch: a deadline on a row, read by the tick, never a thread.

    The row names the session that armed it (`sid`), so a tick reads only its
    own session's watch (P-6). The newest watch of **that session** replaces its
    older ones: arming a watch spends every watch the same session still has
    armed, so an older one cannot put the lane back to sleep after a shorter one
    fired — and a child session's watch never replaces its parent's (AG-7b).
    """
    lane = _text(lane, "arm_watch", "lane")
    watch_id = _text(watch_id, "arm_watch", "watch id")
    mine = str(sid or "")
    older = watches(conn, lane)
    body = {"watch_id": watch_id, "state": "armed",
            "deadline": clock.now(deadline), "event": event,
            "at": clock.now(at)}
    if sid:
        body["sid"] = str(sid)
    body.pop("lens", None)
    made = _append(store, conn, WATCH, lane,
                   "watch:%s:%s" % (lane, watch_id), "note", body, at)
    if made is None:
        return None
    for one in older:
        if str(one.get("watch_id")) == str(watch_id):
            continue
        if str(one.get("sid") or "") != mine:
            continue
        _append(store, conn, WATCH, lane,
                "watch:%s:%s:replaced" % (lane, one.get("watch_id")), "note",
                {"watch_id": one.get("watch_id"), "state": "replaced",
                 "replaced_by": watch_id, "at": clock.now(at)}, at)
    return made


def watches(conn, lane):
    """The lane's watches, latest state each, in the order they were armed.

    This reads the rows by their own state; whether a row still **counts** — a
    wake recorded after it spent it — is `watch_counts`'s answer, and the
    decision points ask that one (BD-3).
    """
    latest = {}
    for body in _payloads(conn, WATCH, lane):
        latest[body.get("watch_id")] = body
    armed = [body for body in latest.values()
             if body.get("state") == "armed" and not body.get("event")]
    return sorted(armed, key=lambda one: int(one.get("seq") or 0))


def watch_belongs(body, sid):
    """Does this watch row belong to the session asking? (a row with none: yes)

    A watch is armed by one session and belongs to it alone (P-6): a row naming
    another session never sleeps or wakes this lane. A row from before the row
    carried its session has no name to compare, and is read as the lane's own.
    """
    named = (body or {}).get("sid")
    if not named:
        return True
    return sid is not None and str(named) == str(sid)


def _newest_wake_seq(conn, lane, sid):
    """The ledger seq the newest recorded wake of this session counts from.

    The **intent's** seq when the wake row names one (`_wake`'s `intent_seq`):
    a wake is written down before its prompt and settled after, so the row's own
    write can be much later than the moment the lane was told — and a watch is
    compared with when the wake was **meant**, not when the restart wrote it
    down (BD-3). A row from before that change counts from its own seq.
    """
    best = None
    for one in _payloads(conn, WAKE, lane):
        named = one.get("session_id")
        if sid and named and str(named) != str(sid):
            continue
        seq = int(one.get("intent_seq") or one.get("seq") or 0)
        if best is None or seq > best:
            best = seq
    return best


def watch_counts(conn, lane, body):
    """Does this watch still count? Read from the ledger, not from a later write.

    A watch is for **one sleep** (GOV-2 R23/R24): the lane's own wake spends it.
    That is **derived** here — a row armed at or before the newest recorded wake
    of its own session no longer counts, whatever the spend wrote or did not
    write — so a crash between a delivered wake and the spend changes nothing:
    the restarted governor reads the same two rows and answers the same way
    (BD-3). The wake counts from its **intent's** seq, so a watch armed after
    the wake was written down — even in the same second, even while the wake's
    own record was still unwritten — counts in full. A row that names no session
    is read against the lane's wakes of any session, as `watch_belongs` reads
    such a row as the lane's own.
    """
    if not isinstance(body, dict) or body.get("state") != "armed":
        return False
    newest = _newest_wake_seq(conn, lane, body.get("sid"))
    return newest is None or int(body.get("seq") or 0) > newest


WATCH_VERB = "watch"
#: GOV-2 R24's watch horizon: no watch may look further ahead than the lane
#: lives. Where the config states the session lease the governor takes
#: (`host_ttl_seconds`, `gov/adapters.py`), that shorter bound is used; otherwise
#: the plan's own lane cap is (GOV-6, row 141: "lane 2 h"). The refusal names
#: which source bounded it.
LANE_CAP_S = 2 * 60 * 60.0


def _watch_horizon(governor):
    """(seconds, where the bound comes from) for a watch's deadline."""
    config = getattr(governor, "config", None)
    configured = None
    if isinstance(config, dict) and config.get("host_ttl_seconds") is not None:
        try:
            configured = float(config["host_ttl_seconds"])
        except (TypeError, ValueError):
            configured = None
    if configured is not None and configured < LANE_CAP_S:
        return configured, "the config's host_ttl_seconds"
    return LANE_CAP_S, "the plan's GOV-6 lane cap"


def watch_handler(governor, report=None, at=None):
    """The spool verb `watch`: a lane arms one watch, its deadline on a row.

    The request's own session names the lane (`sessions.lane`); the payload names
    the watch and its deadline in the store's spelling. A relay-like pattern: the
    operator writes the request (`ops.submit`), the governor is the only applier.

    The deadline is required, in the future, and no further ahead than the lane
    lives (`_watch_horizon`); the watch is armed only for the lane of the
    asking session, so a request naming another lane in its scope is refused.
    """
    def apply(conn, ledger, request):
        payload = request.payload if isinstance(request.payload, dict) else {}
        try:
            row = conn.execute("SELECT lane, state FROM sessions WHERE sid=?",
                               (request.sid,)).fetchone()
        except Exception as exc:               # noqa: BLE001 - one refusal
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.ADAPTER_UNKNOWN,
                "the session's lane cannot be read: %s"
                % (getattr(exc, "detail", None) or type(exc).__name__)) from None
        lane = str((row["lane"] if row is not None else "") or "")
        if not lane:
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.ARGUMENT_MISSING,
                "the request's session names no lane, so no watch is armed")
        import child_sessions
        if str(row["state"] or "") in child_sessions.END_STATES:
            # a watch belongs to an open session: a closed one is not the lane
            # any more, and its deadline would sleep a lane it never watched
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.REQUEST_INVALID,
                "the session that asks is %r, so no watch is armed"
                % (row["state"],))
        scope = str(payload.get("scope") or "").strip()
        if scope and scope != lane:
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.REQUEST_INVALID,
                "a watch is armed only for the lane of the asking session (%r), "
                "not %r" % (lane, scope))
        watch_id = payload.get("watch_id") or "%s:%s" % (
            request.sid, request.request_id)
        deadline = payload.get("deadline")
        if not isinstance(deadline, str) or not deadline.strip():
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.ARGUMENT_MISSING,
                "a watch names its deadline, in the store's spelling")
        try:
            stamp = clock.now(deadline)
        except Exception:                      # noqa: BLE001 - not a time
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.ARGUMENT_MISSING,
                "a watch names its deadline, in the store's spelling") from None
        due = clock.epoch(stamp)
        now_s = clock.epoch(clock.now(at))
        if due is None or now_s is None or due <= now_s:
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.REQUEST_INVALID,
                "the deadline %r is not in the future (GOV-2 R24)"
                % (deadline,))
        horizon, source = _watch_horizon(governor)
        if due - now_s > horizon:
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.REQUEST_INVALID,
                "the deadline is %d s ahead; a watch looks at most %d s ahead "
                "(%s)" % (due - now_s, horizon, source))
        armed = arm_watch(governor.store(), conn, lane, str(watch_id),
                          deadline, at=at, event=payload.get("event"),
                          sid=request.sid)
        if armed is None:
            raise ifc.InterfaceRefused(
                INTERFACE, WATCH_VERB, ifc.DUPLICATE_EVENT,
                "this watch is already armed")
        return {"verb": WATCH_VERB, "request_id": request.request_id,
                "lane": lane, "watch_id": str(watch_id),
                "deadline": armed.get("deadline")}
    return apply


def _newest_ended(governor, lane, view):
    """The session's newest ended turn, by its own id (None when it cannot be read)."""
    host = getattr(governor, "host", None)
    if host is None or not view.session_id or not hasattr(host, "turns"):
        return None
    try:
        turns = list(host.turns(view.session_id) or ())
    except Exception:                          # noqa: BLE001 - no reason, no wake
        return None
    ended = [one for one in turns
             if str((one or {}).get("status") or "").lower() == "ended"]
    return ended[-1] if ended else None


def _turn_id(turn):
    return str((turn or {}).get("turn_id") or (turn or {}).get("ordinal") or "")


def _ended_well(turn):
    """Did this ended turn finish the work it was given (K2's "ended well")?

    A turn that ends on a question did **not**: GOV-2 calls it a stall, so it
    neither counts as a good turn for the provider attempts nor releases a hold
    (the owner's own release does that, GOV-3's limit).
    """
    if not isinstance(turn, dict):
        return False
    if str(turn.get("status") or "").lower() != "ended":
        return False
    try:
        import retry
        if retry.failure_of(turn):
            return False
    except Exception:                          # noqa: BLE001 - unreadable is not well
        return False
    if str(turn.get("outcome") or "").lower() != "completed":
        return False
    return not ends_on_a_question(turn)


def ends_on_a_question(turn):
    """Is the turn's own last line a question? (GOV-2's stall, one rule)"""
    parts = []
    for item in (turn.get("items") if isinstance(turn, dict) else None) or ():
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    lines = [one.strip() for one in "\n".join(parts).splitlines()
             if one.strip()]
    return bool(lines) and lines[-1].endswith("?")


def _last_good_ordinal(governor, view, turn):
    """The ordinal of the newest turn before `turn` that ended well (else 0)."""
    host = getattr(governor, "host", None)
    if host is None or not view.session_id or not hasattr(host, "turns"):
        return 0
    try:
        turns = list(host.turns(view.session_id) or ())
    except Exception:                          # noqa: BLE001 - no reading, no count
        return 0
    this = turn.get("turn_id") if isinstance(turn, dict) else None
    best = 0
    for one in turns:
        if not isinstance(one, dict) or one.get("turn_id") == this:
            continue
        if _ended_well(one):
            best = max(best, int(one.get("ordinal") or 0))
    return best


def _provider_error(governor, lane, view, turn, failure, at=None, wait_base=None):
    """One recorded answer to a turn the provider failed (GOV-3, GOV-2).

    A classified-transient failure is resumed **once**, in the same session, not
    before its wait is over (the wait doubles per attempt, and the one-retry
    limit is `retry.MAX_RETRIES`); a permanent or unclassified one is held and
    reported. The record is per turn, so a second tick reads it instead of
    acting twice, and a restart reads it from the ledger, not from memory.

    K2: the attempt count is only the failures since the last turn of this lane
    that **ended well** — one passing 429 last week is not the first attempt of
    today's failure. Each reason carries its turn's ordinal for that count.
    """
    import retry
    turn_id = _turn_id(turn)
    if not turn_id:
        return None
    reason_id = "provider:%s:%s" % (view.session_id, turn_id)
    conn = governor.store().connection()
    payloads = _payloads(conn, ENTITY, lane)
    seen = {body.get("reason_id") for body in payloads}
    if reason_id in seen:
        return None
    last_good = _last_good_ordinal(governor, view, turn)
    attempts = len({body.get("reason_id") for body in payloads
                    if body.get("kind") == "provider_error"
                    and int(body.get("ordinal") or 0) > last_good})
    answer = retry.plan(failure, attempts, base=wait_base)
    extra = {"class": answer.get("class"), "attempt": answer.get("attempt"),
             "failure": answer.get("failure"), "session_id": view.session_id,
             "turn_id": turn_id, "wait_s": answer.get("wait_s"),
             "ordinal": int(turn.get("ordinal") or 0)}
    if answer.get("retry"):
        record(governor.store(), conn, lane, "provider_error", reason_id,
               "The provider failed the lane's turn (%s); the governor resumes "
               "it in the same session." % answer.get("class"), at=at,
               detail="attempt %s after %ss" % (answer.get("attempt"),
                                                answer.get("wait_s")),
               due_at=clock.after(clock.now(at), answer.get("wait_s") or 0),
               extra=extra)
        return {"kind": "provider_error", "reason_id": reason_id,
                "recorded": "due"}
    hold(governor.store(), conn, lane, reason_id, answer.get("reason"), at=at,
         extra=extra)
    return {"kind": "provider_error", "reason_id": reason_id,
            "recorded": HELD, "class": answer.get("class"),
            "why": answer.get("reason")}


def _spend_watch(store, conn, lane, watch_id, *, at=None, why=""):
    """A watch that has fired is spent: its row stops being armed (GOV-2 R24).

    The note is another row on the same watch id, so `watches` (armed only) no
    longer answers with it: it silences nothing that comes after it, and its own
    reason — recorded before this call — is what wakes the lane once. The id is
    kept as it came: a row written without one is spent by its own event
    (`watch:<lane>:None:fired`), never left armed (P-7).
    """
    body = {"watch_id": watch_id, "state": "fired", "why": str(why or ""),
            "at": clock.now(at)}
    return _append(store, conn, WATCH, lane,
                   "watch:%s:%s:fired" % (lane, watch_id), "note", body, at)


def spend_watches(governor, lane, sid, *, at=None, before=None,
                  why="the lane woke; the watch is spent"):
    """One sleep, one watch: spend every armed watch of the lane's own session.

    `GOV-2`'s watch is for **one** sleep: a wake of the lane — for whatever
    reason — or the close of the child it waited for spends it. Who wants to
    sleep again arms again. Only a row this session armed is spent
    (`watch_belongs`), so another session's row is left alone, and only a row
    armed **before** the wake was written down (`before`: its intent's seq,
    BD-3): a watch armed after that news is for the next sleep and counts in
    full, whatever the acknowledgement said — a fresh one or a duplicate id —
    and no comparison here reads a clock.

    A reason already recorded is not withdrawn by the spend: R24's deadline
    wake stands as the ledger holds it, and the crash rule keeps it (nothing
    withdrawn). What the spend stops is the watch sleeping the lane again
    (AG-6) and, for a row spent before its deadline, its deadline wake
    altogether (AG-7a's bound). The write is the record of that; the answer is
    derived — a row armed at or before the lane's own newest recorded wake no
    longer counts (`watch_counts`) — so a kill between the wake and this call
    changes nothing (BD-3).
    """
    conn = governor.store().connection()
    spent = []
    for body in watches(conn, lane):
        if not watch_belongs(body, sid):
            continue
        if before is not None and int(body.get("seq") or 0) >= int(before):
            continue
        _spend_watch(governor.store(), conn, lane, body.get("watch_id"),
                     at=at, why=why)
        spent.append({"watch_id": body.get("watch_id"),
                      "deadline": body.get("deadline"), "unreadable":
                      body.get("deadline") is None, "why": why})
    return spent


def spend_due_watches(governor, lane, sid, at=None):
    """Spend every due watch of this lane's own open session; name them.

    A held lane wakes nothing — a due watch neither: its deadline has passed and
    the one reason it owed is spent here and named in the tick's answer, so the
    watch cannot fire at the lane later on a deadline nobody watched (GOV-2,
    P-4). The newest watch of a lane replaces the older ones, so at most one row
    per lane is armed after the arm path has run.
    """
    conn = governor.store().connection()
    now = clock.epoch(clock.now(at))
    spent = []
    for body in watches(conn, lane):
        if not watch_belongs(body, sid) or not watch_counts(conn, lane, body):
            continue
        try:
            deadline = clock.epoch(body.get("deadline"))
        except Exception:                      # noqa: BLE001 - an unreadable row
            deadline = None
        watch = liveness.Watch(lane=lane, deadline=deadline,
                               event=body.get("event"), watcher_alive=False)
        if not liveness.watch_due([watch], now):
            continue
        why = "the lane is held; the watch is spent, not fired at it"
        _spend_watch(governor.store(), conn, lane, body.get("watch_id"),
                     at=at, why=why)
        spent.append({"watch_id": body.get("watch_id"),
                      "deadline": body.get("deadline"),
                      "unreadable": deadline is None, "why": why})
    return spent


def _watch_reasons(conn, lane, at, sid=None):
    """(b) the lane's newest armed watch, whose deadline has passed.

    The rule is `liveness.watch_due`'s, read once per row: a watcher that died
    silently is exactly the case the row exists for. Only the newest watch of
    the lane's own session is read (a row naming another session is not this
    lane's, P-6). A row whose deadline cannot be read counts as passed and names
    itself — it wakes its lane, and the tick goes on for the others (GOV-2 R24).
    """
    now = clock.epoch(clock.now(at))
    rows = [one for one in watches(conn, lane)
            if watch_belongs(one, sid) and watch_counts(conn, lane, one)]
    if not rows:
        return []
    body = rows[-1]
    try:
        deadline = clock.epoch(body.get("deadline"))
    except Exception:                          # noqa: BLE001 - an unreadable row
        deadline = None
    watch = liveness.Watch(lane=lane, deadline=deadline,
                           event=body.get("event"), watcher_alive=False)
    if not liveness.watch_due([watch], now):
        return []
    if deadline is None or body.get("deadline") is None:
        detail = "the deadline %r cannot be read" % (body.get("deadline"),)
    else:
        detail = "deadline %s" % (body.get("deadline"),)
    return [{"kind": "watch_due",
             "reason_id": "watch:%s" % body.get("watch_id"),
             "watch_id": body.get("watch_id"),
             "text": "The watch the lane armed has passed its "
                     "deadline; the governor wakes it.",
             "detail": detail}]


def _run_digest(conn, lane):
    """The plan digest the lane's newest run started on, or None (PLN-5).

    A plan the run was dispatched on is not news for that run: the lane is
    already coding it, and a wake for it would spend a turn on nothing.
    """
    try:
        row = conn.execute(
            "SELECT r.id FROM runs r JOIN sessions s ON s.sid=r.session_id "
            "WHERE s.lane=? OR s.name=? ORDER BY r.rowid DESC LIMIT 1",
            (lane, ">> " + str(lane))).fetchone()
        if row is None:
            return None
        import plan_watch
        return plan_watch.run_digest(conn, row[0])
    except Exception:                          # noqa: BLE001 - no reading, no news
        return None


def _input_seq(conn, entity, entity_id):
    """The ledger seq at which the input came to be for its lane, or None.

    Never a later row about it: a **directive**'s age is its `create` event —
    the governor's own write-back is written after it, and an acknowledgement
    does not make the owner's words younger than a hold that followed them
    (review 24) — and a **plan**'s age is the event that **published** it, not
    its draft, so a plan drafted before a start and published after it is news
    for that start's lane. A row with no ledger event of its own is None: it has
    no order to be older than a hold by, or to be covered by a start or a wake.
    """
    rows = conn.execute(
        "SELECT seq, id FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq", (entity, str(entity_id))).fetchall()
    if not rows:
        return None
    if entity == "plan":
        publish = "plan:%s:PUBLISHED:" % entity_id
        for row in rows:
            if str(row["id"]).startswith(publish):
                return int(row["seq"])
        return None
    return int(rows[0]["seq"])


def _covered_seq(conn, lane):
    """The seq up to which this lane's input has already been carried, or 0.

    Two records pass input on: a **start** (its own prompt note is the order,
    with the directives and the plan by name) and a **wake** (the reason it
    answers). Whatever an input's own ledger row predates is covered by them —
    read by the ledger's sequence, never by a clock of whole seconds.

    Both name **what their writer had read**, not when the record was written:
    a wake carries `collect_seq` (the ledger as `collect` found it) and a start
    carries `order_seq` (the ledger as the order was put together). The command
    line is a second writer, so input can land between that read and the record
    — and it is news, never swallowed (r2). A record from before those fields
    has no such order and covers up to its own seq.
    """
    best = 0
    for sql, args in (
            ("SELECT MAX(COALESCE(json_extract(payload, '$.collect_seq'), seq)) "
             "AS seq FROM events WHERE entity_type=? AND entity_id=?",
             (WAKE, str(lane))),
            ("SELECT MAX(COALESCE(json_extract(payload, '$.order_seq'), seq)) "
             "AS seq FROM events WHERE entity_type='prompt' "
             "AND entity_id=? AND json_extract(payload, '$.kind')='start'",
             (str(lane),))):
        row = conn.execute(sql, args).fetchone()
        if row is not None and row["seq"] is not None:
            best = max(best, int(row["seq"]))
    return best


def _new_input(governor, conn, lane, ticket):
    """(c) a directive or a published plan for the ticket that is still news.

    News is the **ledger's own order**, never a clock of whole seconds
    (`created_at > the last wake's at` was the old test: input written in the
    lane's last wake's own second was no news at all, so a released lane stayed
    held — r2). Input is news when all of these hold:

    * it **stands** — a superseded directive is history, read through the
      register's own `current_directives`;
    * no reason of its own is recorded (`directive:<id>`, `plan:<id>`): a wake
      that answered it is the ledger's record that it was passed on;
    * its own ledger row is **after** what the start and the wake have already
      carried (`_covered_seq`). A row with no ledger event of its own (a store
      built row by row, a fixture) has no order to be covered by, so it is news.

    A plan the run was dispatched on is still not news (PLN-5).
    """
    if not ticket:
        return []
    covered = _covered_seq(conn, lane)
    answered = {body.get("reason_id") for body in _payloads(conn, ENTITY, lane)}
    running = _run_digest(conn, lane)
    out = []
    for row in governor.register().current_directives(ticket):
        reason_id = "directive:%s" % row["id"]
        if reason_id in answered:
            continue
        seq = _input_seq(conn, "directive", row["id"])
        if seq is not None and seq <= covered:
            continue
        out.append({"kind": "new_input", "reason_id": reason_id,
                    "text": "The owner wrote a directive for this lane; "
                            "the governor passes it on.",
                    "detail": "directive %s" % row["id"]})
    for row in conn.execute(
            "SELECT id, digest FROM plans WHERE ticket_key=? AND "
            "published_at IS NOT NULL ORDER BY published_at, id", (ticket,)):
        reason_id = "plan:%s" % row["id"]
        if reason_id in answered:
            continue
        if running and row["digest"] == running:
            continue
        seq = _input_seq(conn, "plan", row["id"])
        if seq is not None and seq <= covered:
            continue
        out.append({"kind": "new_input", "reason_id": reason_id,
                    "text": "The lane's plan is published; the governor "
                            "tells it to go on.",
                    "detail": "plan %s" % row["id"]})
    return out


def collect(governor, lane, view, ticket=None, at=None, wait_base=None):
    """Every reason the tick can see for this lane, recorded; what to do with them.

    The answer is one object, and the first thing it says is whether the lane is
    **held**: a held lane wakes nothing — a due watch neither: the watch is
    spent and named here, and any pending watch reason is dropped, so it cannot
    fire at the lane later (GOV-2's first state, P-4).

    A **stall hold** (`stall:<sid>:<dep>`) stands as long as ITS dependency is
    open and falls by itself when it closes: the fall is read here, from the
    facts of this tick, and records the lane's one "go on" for that dependency
    (`dependency_done:<sid>:<dep>`). Any other hold keeps K2's release: a later
    turn of the session that ended well, or the owner's/tracker's new input.

    A turn the provider failed is answered by `_provider_error` instead of the
    plain "the turn ended" reason: waking at once would retry without the wait
    the classifier named, and waking twice would be the second retry RQ5-28
    refuses.
    """
    import turns
    conn = governor.store().connection()
    # the ledger as this collect found it: what a wake from here may be said to
    # have carried (r2). A directive or a plan that lands after this read is
    # news for the next tick, even though its row predates the wake's own.
    seen = _ledger_seq(conn)
    sid = getattr(view, "session_id", None)
    found = []
    turn = _newest_ended(governor, lane, view)
    failure = None
    if turn is not None:
        import retry
        failure = retry.failure_of(turn)
    if failure:
        one = _provider_error(governor, lane, view, turn, failure, at=at,
                              wait_base=wait_base)
        if one:
            found.append(one)
    # GOV-2's wake for an ended turn is the turn's own record's decision
    # (gov/turns.py, one answer per turn): recording it here as well sent two
    # prompts for one turn.
    found.extend(_new_input(governor, conn, lane, ticket))
    # K2: the owner's or the tracker's new input releases the holds it is
    # **newer** than, and the input itself is the reason the lane goes on with.
    # An input older than a hold — a directive whose own failure made the hold
    # a tick later — neither lifts it nor is lost: it stays owed and goes out
    # when something newer (or the owner) releases the hold (r3).
    if any(one.get("kind") == "new_input" for one in found):
        order = _newest_input_seq(conn, found)
        ready = None if order is None else [
            one.get("reason_id") for one in held(conn, lane)
            if one.get("reason_id") and int(one.get("seq") or 0) < order]
        if order is None or ready:
            release(governor.store(), conn, lane,
                    "new input from the owner or the tracker arrived", at=at,
                    only=ready)
    # a stall hold whose dependency ended falls by itself, before the held read
    fell = _fall_holds(governor, conn, lane, sid, at)
    # K2 for the other holds: a hold ends when a later turn of this session
    # ended well. A dependency's hold is not this rule's (it stands while the
    # dependency is open, `_fall_holds`); a hold this turn just made is not
    # released by the same turn.
    if held(conn, lane) and turn is not None and _ended_well(turn):
        just = _turn_id(turn)
        ready = [one.get("reason_id") for one in held(conn, lane)
                 if one.get("reason_id")
                 and not str(one["reason_id"]).startswith("stall:")
                 and one.get("turn_id") != just]
        if ready:
            release(governor.store(), conn, lane,
                    "a later turn of the session ended well", at=at,
                    only=ready, turn_id=just)
    if held(conn, lane):
        spent = spend_due_watches(governor, lane, sid, at=at)
        dropped = []
        for body in pending(conn, lane):
            if body.get("kind") != "watch_due" or not body.get("reason_id"):
                continue
            drop(governor.store(), conn, lane, body["reason_id"],
                 "the lane is held; the watch's wake is dropped", at=at)
            dropped.append(body["reason_id"])
        return {"due": [], "held": held(conn, lane), "spent": spent,
                "dropped": dropped, "fell": fell, "seen_seq": seen}
    found.extend(_watch_reasons(conn, lane, at, sid=sid))
    for body in found:
        if body.get("recorded"):
            continue
        record(governor.store(), conn, lane, body["kind"], body["reason_id"],
               body.get("text"), at=at, detail=body.get("detail"))
        if body.get("kind") == "watch_due":
            # the reason is on the row first; then the watch is spent, so it
            # silences nothing after it (GOV-2 R24). A row written without an id
            # is spent by its own event too (P-7).
            _spend_watch(governor.store(), conn, lane, body.get("watch_id"),
                         at=at, why=body.get("detail"))
    return {"due": due(conn, lane, at), "held": [], "spent": [],
            "dropped": [], "fell": fell, "seen_seq": seen}


def _ledger_seq(conn):
    """The ledger's newest seq now: the order a reader at this moment has seen."""
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM events").fetchone()
    return int(row["seq"]) if row is not None and row["seq"] is not None else 0


def _newest_input_seq(conn, found):
    """The seq of the newest input in `found`, or None when none has one.

    An input's order is its own ledger event (`directive:<id>:create:1`, or the
    plan's row); a store built row by row has none, and such an input has no
    order to be older than a hold by.
    """
    best = None
    for one in found or ():
        if one.get("kind") != "new_input":
            continue
        reason = str(one.get("reason_id") or "")
        if reason.startswith("directive:"):
            seq = _input_seq(conn, "directive", reason[len("directive:"):])
        elif reason.startswith("plan:"):
            seq = _input_seq(conn, "plan", reason[len("plan:"):])
        else:
            seq = None
        if seq is not None and (best is None or seq > best):
            best = seq
    return best


def _fall_holds(governor, conn, lane, sid, at=None):
    """Every stall hold whose lane has no dependency left open falls, once.

    The hold names its session and its dependency (`stall:<sid>:<dep>`); the
    session's dependencies are read now (`turns._open_dependencies`). One that
    is still open keeps the hold — the sleep is not over while any of them runs,
    and one dependency's close among others is not its end (AG-13). When the
    session has none left the hold falls and records the lane's one "go on"
    (`dependency_done:<sid>:<dep>`), and the release names the turn the hold
    answered (AG-2). An unreadable dependency set keeps every hold: unreadable
    is held, never ended.
    """
    import turns
    released = []
    sessions = {str(row["sid"]) for row in conn.execute(
        "SELECT sid FROM sessions WHERE lane=? OR sid=?",
        (str(lane), str(sid))).fetchall() if row["sid"]}
    for body in held(conn, lane):
        reason_id = str(body.get("reason_id") or "")
        if not reason_id.startswith("stall:"):
            continue
        owner, dep = None, None
        for candidate in sessions:
            prefix = "stall:%s:" % candidate
            if reason_id.startswith(prefix):
                owner, dep = candidate, reason_id[len(prefix):]
                break
        if owner is None or not dep:
            continue
        deps, _why = turns._open_dependencies(governor, owner)
        if deps is None or deps:
            continue
        release(governor.store(), conn, lane,
                "the dependency %r ended" % (dep,), at=at, only=[reason_id],
                turn_id=body.get("turn_id"))
        done_id = "dependency_done:%s:%s" % (owner, dep)
        record(governor.store(), conn, lane, "turn_ended", done_id, turns.GO_ON,
               at=at, detail="the dependency %r ended; the lane goes on"
                             % (dep,))
        released.append({"reason_id": reason_id, "dependency": dep,
                         "reason": done_id})
    return released


def quiet_ticket(tracker, ticket):
    """(state, code): the ticket's own state, or why it cannot be read.

    A ticket whose tracker state is done, cancelled or blocked starts and wakes
    nothing; an unreadable one is a refusal the caller pages once (W6).
    """
    if tracker is None:
        return None, "no tracker"
    try:
        view = tracker.read_ticket(ticket)
    except Exception as exc:                   # noqa: BLE001 - unreadable is a no
        return None, getattr(exc, "code", type(exc).__name__)
    state = str(getattr(view, "state", "") or "").strip().upper()
    return state, None


def is_quiet(state, tracker=None):
    """Is the platform's word one of the harness's quiet states (r25 2)?

    `state` is what `read_ticket` answered (the platform's word, as
    `quiet_ticket` passes it: stripped and upper-cased); the quiet set is
    harness words, so each is translated through the adapter's own map (the gate
    forwards it) and compared without regard to case -- "Done" and "DONE" are
    one state. Without a tracker the words are compared as they came, still
    case-blind.
    """
    if not state:
        return False
    wanted = str(state).strip().casefold()
    reader = getattr(tracker, "platform_word", None)
    if not callable(reader):
        return any(str(one).casefold() == wanted
                   for one in QUIET_TICKET_STATES)
    for one in QUIET_TICKET_STATES:
        try:
            if str(reader(one)).strip().casefold() == wanted:
                return True
        except Exception:                  # noqa: BLE001 - one word, one answer
            continue
    return False
