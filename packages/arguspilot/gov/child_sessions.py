#!/usr/bin/env python3
"""child_sessions — SES-1/R20: a lane's child session, on its spool request.

The plan's words (SES-1, row 139): "a child session (a subtask or subagent of a
lane) is `>> ` plus its parent's full name, so a child of `>> s1/ledger` is
`>> >> s1/ledger`", and "a child session is created by the governor on the
lane's spool request and the parent link lives in `control.db`". GOV-6's R20:
"a child session takes its own slot lease before the governor creates it, so a
lane cannot add a running agent the cap does not count".

This is that verb — `child` — as one spool handler. The request names its parent
(a session id, a lane, or the run's assignment), a purpose, and the order text
the child is to start on; it supplies **no** fact about slots or ids, because
those are the governor's own: the slot lease is taken here, the id is the host's,
and the name is the one rule above.

  * **the parent** must be a live, bound session of the lane it claims; an
    unknown or closed parent is refused by name, and so is a lane under a hold;
  * **the slot** is taken *before* the create, and given back if the create or
    the read-back does not land — a lane cannot add an agent the cap does not
    see;
  * **the create** is the lane start's own adapter call and labels
    (`host.bind(lane, lease_id, slot_key, parent_sid=..., parent_title=...)`):
    the title comes out as `>> ` plus the parent's title, so a child of a child is
    one more prefix (the plan allows it: Rev 19's row names the nesting), and
    the host writes the row whose `parent_sid` is the parent link in `control.db`;
  * **a kill between the lease, the create and the row** is repaired from the
    intent event written first: a later request for the same parent and purpose
    finds the session by its label (the adapter's look-up by lease id) and never
    makes a second;
  * **the parent is told** the child's id through the one outbound path, scanned
    like every other outbound text;
  * **closing a parent names an open child** (`open_children`): a parent with a
    child still open is not closed silently and the child is not orphaned.

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import outbound_scan  # noqa: E402

INTERFACE = "ChildSession"
VERB = "child"
#: The intent and the outcome of one child, as ledger events.
ENTITY = "child_session"
#: The link this module reads and writes: the sessions table's own column.
LINK = "parent_sid"
#: The states a child's row holds once it is closed: `_end_child` and the tick's
#: session end write `closed`, the dispatcher's gone-session close writes
#: `missing`, and a child's own outcome is `ended`. ONE list: every question of
#: "is this child still open" (`open_children`, `upkeep`) reads it.
END_STATES = ("closed", "missing", "ended")
ORDER_LIMIT = 60_000
NAME_PREFIX = ">> "


class ChildRefused(RuntimeError):
    """A child session the governor will not open; `code` names why."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail or ""))


def handler(governor, report=None, at=None):
    """The spool verb `child`: record the intent; the tick opens it after take().

    The spool's own transaction is closed before `open_pending` runs: the lease
    and the create are their own writes, and two connections to one store would
    lock each other.
    """

    def run(conn, ledger, request):
        return queue_child(governor, request, conn, ledger, at=at)

    return run


def queue_child(governor, request, conn, ledger, at=None):
    """Validate the request and record its intent (no lease, no create here)."""
    payload = request.payload if isinstance(request.payload, dict) else {}
    purpose = str(payload.get("purpose") or "").strip()
    if not purpose:
        raise ChildRefused("child_purpose_missing",
                           "a child is opened for a stated purpose")
    parent = _parent(conn, payload)
    lane = str(parent["lane"] or "").strip()
    if not lane:
        raise ChildRefused("child_parent_unknown",
                           "the parent's row names no lane")
    _mine_to_ask(conn, request, parent)
    order, path = _order_of(payload, governor, parent)
    if not order.strip():
        raise ChildRefused("child_order_missing",
                           "a child starts on an order text or a brief file")
    if len(order) > ORDER_LIMIT:
        raise ChildRefused("child_order_too_long",
                           "the order is %d characters, over %d"
                           % (len(order), ORDER_LIMIT))
    policy = _policy(governor)
    _scanned("child order %s" % (request.request_id,), order, policy)
    _not_held(governor, lane, parent["sid"])
    key = intent_id(parent["sid"], purpose, order)
    known = _recorded(conn, key) or {}
    if known.get("state") == "opened" and known.get("child_sid"):
        return dict(known, adopted=True, verb=VERB,
                    request_id=request.request_id)
    _note(ledger, conn, key, {
        "state": "queued", "parent_sid": parent["sid"], "lane": lane,
        "purpose": purpose, "order": order, "brief": path,
        "request_id": request.request_id, "at": clock.now(at)})
    return {"state": "queued", "intent": key, "parent_sid": parent["sid"],
            "verb": VERB, "request_id": request.request_id}


def _mine_to_ask(conn, request, parent):
    """The asker may name only its own lane's session (the spool names it)."""
    requester = str(getattr(request, "sid", "") or "")
    if not requester:
        raise ChildRefused("child_not_your_lane",
                           "the request names no session of its own")
    row = conn.execute("SELECT * FROM sessions WHERE sid=?",
                       (requester,)).fetchone()
    if row is None:
        raise ChildRefused("child_not_your_lane",
                           "the requesting session %r has no row" % (requester,))
    if str(parent["sid"]) == requester:
        return True
    if (str(parent["lane"] or "") == str(row["lane"] or "")
            and parent["parent_sid"] is None):
        return True
    raise ChildRefused(
        "child_not_your_lane",
        "%s asks from %s; %s is not that lane's own session"
        % (requester, row["lane"], parent["sid"]))


def open_pending(governor, report=None, at=None):
    """Every step of every child, once per tick.

    A queued intent is opened; a child created whose order did not land is told
    again (its own step, its own prompt id); an open child whose word to the
    parent did not land is told; a child whose turn has ended is finished (its
    last message read, the parent told, the row closed, the slot given back).
    """
    conn = governor.store().connection()
    rows = conn.execute(
        "SELECT entity_id, payload FROM events WHERE entity_type=? "
        "ORDER BY seq", (ENTITY,)).fetchall()
    latest = {}
    for row in rows:
        try:
            latest[row["entity_id"]] = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
    out = []
    for key, body in sorted(latest.items()):
        state = body.get("state")
        if state in ("queued", "intent"):
            out.append(_attempt(governor, key, body, at, report, open_one))
        elif state == "created":
            out.append(_attempt(governor, key, body, at, report,
                                _order_step))
        elif state == "opened":
            if (body.get("notice") or {}).get("state") not in (
                    "delivered", "done", "dropped"):
                out.append(_attempt(governor, key, body, at, report,
                                    _notify_one))
            else:
                out.append(_attempt(governor, key, body, at, report,
                                    _finish_step))
        elif state == "ended":
            # the child is closed and its slot is back; its result still has to
            # reach the parent, under the same prompt id, until it does. A
            # notice the parent's close dropped is an end state too: noted
            # once, never again (a closed parent does not reopen).
            if (body.get("notice") or {}).get("state") not in (
                    "delivered", "done", "dropped"):
                out.append(_attempt(governor, key, body, at, report,
                                    _notify_done))
    return out


def _attempt(governor, key, body, at, report, step):
    """One step of one intent, named: a no-room wait stays queued."""
    try:
        return step(governor, key, body, at=at, report=report)
    except ChildRefused as exc:
        if exc.code == "child_no_slot":
            # the cap has no room yet: the intent waits, it is not refused
            _note(governor.store(), governor.store().connection(), key, dict(
                body, state="queued", reason=exc.code, detail=exc.detail,
                at=clock.now(at)))
            return {"intent": key, "state": "queued", "reason": exc.code,
                    "detail": exc.detail}
        _note(governor.store(), governor.store().connection(), key, dict(
            body, state="refused", code=exc.code, detail=exc.detail,
            at=clock.now(at)))
        return {"intent": key, "state": "refused", "code": exc.code,
                "detail": exc.detail}
    except Exception as exc:                     # noqa: BLE001 - one intent, named
        return {"intent": key, "state": "refused",
                "code": getattr(exc, "code", None) or "child_error",
                "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}


def _notify_one(governor, key, body, at=None, report=None):
    """The word to the parent, on its own: the child is already open."""
    conn = governor.store().connection()
    parent = conn.execute("SELECT * FROM sessions WHERE sid=?",
                          (body["parent_sid"],)).fetchone()
    if parent is None:
        raise ChildRefused("child_parent_unknown", "the parent's row is gone")
    policy = _policy(governor)
    result = _tell_parent(governor, parent, body, at, policy)
    _note(governor.store(), conn, key, dict(body, notice=result, at=clock.now(at)))
    return dict(body, notice=result)


def child_key(lane, key):
    """One child's own lane key: its lane, and this intent's digest.

    Two children of one lane are two keys: a slot, a lease owner or a metadata
    lane that only said "<lane>/child" would mix them, and one child ending
    would free the other's slot.
    """
    return "%s/child/%s" % (str(lane).strip("/"), str(key).rsplit(":", 1)[-1][:8])


def _acquire(governor, owner_key):
    """The child's own lease, under its own key and its own owner string."""
    import uuid
    key = "%s/%s" % (owner_key, uuid.uuid4().hex[:8])
    return key, governor.leases().acquire(
        "session", key, "governor/%s" % (owner_key,),
        (ifc.ProcessIdentity.current(),),
        governor.host.ttl_seconds if governor.host is not None else 14400)


def open_one(governor, key, body, at=None, report=None):
    """One queued intent: the lease, the create, the row — its order is its own step."""
    conn = governor.store().connection()
    parent = conn.execute("SELECT * FROM sessions WHERE sid=?",
                          (body["parent_sid"],)).fetchone()
    if parent is None:
        raise ChildRefused("child_parent_unknown",
                           "the parent's row is gone")
    record = _live(governor, parent)
    lane = str(parent["lane"] or body.get("lane") or "")
    if report is not None:
        import dispatch
        room = dispatch.room_left(report, dispatch.planner_children(governor))
        if room is not None and room <= 0:
            raise ChildRefused("child_no_slot",
                               "the cap has no room for another lane")
    mine = child_key(lane, key)
    lease_id = str(body.get("lease_id") or "")
    slot_key = str(body.get("slot_key") or "")
    if not lease_id:
        slot_key, lease = _acquire(governor, mine)
        lease_id = lease.lease_id
    _note(governor.store(), conn, key, dict(body, state="intent",
                                            lease_id=lease_id,
                                            slot_key=slot_key,
                                            at=clock.now(at)), at)
    try:
        binding = governor.host.bind(
            mine, lease_id, slot_key, parent_sid=parent["sid"],
            parent_title=str(parent["name"] or ""), model=None,
            workspace_root=getattr(record, "cwd", None) or None)
    except ifc.InterfaceRefused as exc:
        _abandon(governor, lease_id, mine)
        raise ChildRefused("child_create_refused",
                           "%s: %s" % (exc.code, exc.detail or "")) from None
    state = str(getattr(binding, "state", "") or "")
    child_sid = getattr(binding, "session_id", None)
    if state != "done" or not child_sid:
        _abandon(governor, lease_id, mine)
        raise ChildRefused("child_create_refused",
                           "the host answered %r%s"
                           % (state, (" (%s)" % getattr(binding, "detail", ""))
                              if getattr(binding, "detail", None) else ""))
    row = conn.execute("SELECT * FROM sessions WHERE sid=?",
                       (str(child_sid),)).fetchone()
    name = str(row["name"]) if row is not None else ""
    slot_id = getattr(binding, "slot_id", None)
    if slot_id:
        import caps
        try:
            caps.rename_slot(governor.leases(), slot_id,
                             getattr(binding, "slot_key", None) or slot_key,
                             str(child_sid))
        except ifc.InterfaceRefused as exc:
            _abandon(governor, lease_id, mine)
            raise ChildRefused("child_create_refused",
                               "the slot was not renamed: %s"
                               % (exc.detail or exc.code,)) from None
    # the child exists and holds its slot: the row says so before its order, and
    # the order is a step of its own (the same prompt id on every retry)
    created = {"state": "created", "parent_sid": parent["sid"],
               "child_sid": str(child_sid), "name": name, "lane": mine,
               "purpose": body.get("purpose"), "order": body.get("order"),
               "lease_id": lease_id, "slot_key": slot_key,
               "slot_id": slot_id, "at": clock.now(at)}
    _note(governor.store(), conn, key, created, at)
    return _order_step(governor, key, created, at=at, report=report)


def _order_step(governor, key, body, at=None, report=None):
    """The child's order: its own prompt id, retried until it lands."""
    conn = governor.store().connection()
    child_sid = str(body["child_sid"])
    if not _known(governor, child_sid):
        # the host no longer knows the session: ended, not retried for ever
        _end_child(governor, key, body, at, code="child_session_gone",
                   outcome="the host no longer knows the session")
        return dict(body, state="ended", code="child_session_gone")
    parent = conn.execute("SELECT * FROM sessions WHERE sid=?",
                          (body["parent_sid"],)).fetchone()
    policy = _policy(governor)
    try:
        sent = _send_order(governor, child_sid, str(body.get("order") or ""),
                           policy)
    except ChildRefused as exc:
        _note(governor.store(), conn, key, dict(
            body, order_step={"state": "refused", "code": exc.code,
                              "detail": exc.detail, "at": clock.now(at)}), at)
        return dict(body, state="created", code=exc.code)
    step = dict(sent)
    if step.get("state") != "done":
        # the host's own answer is kept, and an unknown one is read back through
        # its prompts under the same id before anything is believed
        step["read_back"] = _prompt_seen(governor, child_sid,
                                         str(step.get("prompt_id") or ""))
    opened = dict(body, state="opened", order_step=step, at=clock.now(at))
    _note(governor.store(), conn, key, opened, at)
    opened["notice"] = _tell_and_note(governor, conn, key, parent, opened, at,
                                      policy)
    opened["open_children"] = open_children(conn, parent["sid"])
    return opened


def _gone(exc):
    """The host's answer says the session is not there (never guessed otherwise)."""
    code = str(getattr(exc, "code", "") or "")
    text = str(exc or "").lower()
    return code == ifc.KEY_LOOKUP_MISSING or "key_lookup_missing" in text \
        or "session not found" in text or "40401" in text


def _prompt_seen(governor, sid, prompt_id):
    """Is that prompt among the session's queued or finished ones? (host's read)"""
    if not prompt_id:
        return False
    try:
        pending = governor.host.prompts(sid)
    except Exception:                            # noqa: BLE001 - unreadable is no
        return False
    active = getattr(pending, "active", None) or {}
    if isinstance(active, dict) and active.get("prompt_id") == prompt_id:
        return True
    return prompt_id in (getattr(pending, "queued", ()) or ())


def _known(governor, sid):
    """Does the host still know this session? An unreadable answer is not gone."""
    try:
        governor.host.session(sid)
        return True
    except Exception as exc:                     # noqa: BLE001 - by its own words
        return not _gone(exc)


def _end_child(governor, key, body, at=None, *, code="child_closed",
               outcome=""):
    """A child that is done or gone: its row closed, its lease and slot back."""
    conn = governor.store().connection()
    child_sid = str(body.get("child_sid") or "")
    if child_sid:
        try:
            conn.execute("UPDATE sessions SET state='closed' WHERE sid=?",
                         (child_sid,))
            conn.commit()
        except Exception:                        # noqa: BLE001 - already gone
            pass
        slot_id = body.get("slot_id")
        if slot_id:
            try:
                governor.leases().release_slot(slot_id, child_sid)
            except ifc.InterfaceRefused:
                pass
    # the close of the child the lane waited for spends the lane's watch: the
    # sleep it armed is over (GOV-2 R23, AG-6)
    _spend_parent_watches(governor, str(body.get("parent_sid") or ""), at,
                          "the child %s closed" % (child_sid or "(unknown)",))
    lease_id = str(body.get("lease_id") or "")
    if lease_id:
        _abandon(governor, lease_id, str(body.get("lane") or ""))
    ended = dict(body, state="ended", code=code, outcome=outcome,
                 at=clock.now(at))
    _note(governor.store(), conn, key, ended, at)
    return ended


def _spend_parent_watches(governor, parent_sid, at, why):
    """The parent's own armed watches, spent by its child's close (AG-6)."""
    if not parent_sid:
        return []
    import reasons
    try:
        row = governor.store().connection().execute(
            "SELECT lane FROM sessions WHERE sid=?", (parent_sid,)).fetchone()
        if row is None:
            return []
        return reasons.spend_watches(governor, str(row["lane"]), parent_sid,
                                     at=at, why=why)
    except Exception:                            # noqa: BLE001 - the close stands
        return []


def _notify_done(governor, key, body, at=None, report=None):
    """The result, to the parent, on its own step: nothing else moves."""
    conn = governor.store().connection()
    parent = conn.execute("SELECT * FROM sessions WHERE sid=?",
                          (body["parent_sid"],)).fetchone()
    if parent is None or str(parent["state"] or "") == "closed":
        ended = dict(body, notice={"state": "dropped",
                                   "reason": "the parent is closed"},
                     at=clock.now(at))
        _note(governor.store(), conn, key, ended, at)
        return ended
    notice = _tell_parent(governor, parent, body, at, _policy(governor),
                          done=True)
    ended = dict(body, notice=notice, at=clock.now(at))
    _note(governor.store(), conn, key, ended, at)
    return ended


def _finish_step(governor, key, body, at=None, report=None):
    """A child whose turn has ended is read, told, closed and its slot freed."""
    child_sid = str(body["child_sid"])
    try:
        record = governor.host.session(child_sid)
    except Exception as exc:                     # noqa: BLE001 - by its own words
        if not _gone(exc):
            return dict(body, state="opened",
                        unreadable=getattr(exc, "code", None) or "unknown")
        record = None
    if record is None:
        ended = _end_child(governor, key, body, at,
                           code="child_session_gone",
                           outcome="the host no longer knows the session")
        return ended
    # only a stated end finishes a child: an empty or unknown activity is not one
    finished_states = ("idle", "completed", "interrupted", "ended")
    activity = str(getattr(record, "activity", None) or "").lower()
    if activity not in finished_states:
        if activity:
            # a running child follows the lane's own stall rule: watched, one page
            _stalled(governor, body, record, at, report)
        return dict(body, state="opened", activity=activity or None)
    order_state = str((body.get("order_step") or {}).get("state") or "")
    if order_state != "done":
        # a child that never took its order looks idle too: the order is retried
        # (and read back) before anything is called finished
        return _order_step(governor, key, body, at=at, report=report)
    try:
        pending = governor.host.prompts(child_sid)
    except Exception as exc:                     # noqa: BLE001 - unreadable, named
        return dict(body, state="opened",
                    unreadable=getattr(exc, "code", None)
                    or "prompts_unreadable")
    if getattr(pending, "active", None) or getattr(pending, "queued", ()):
        return dict(body, state="opened", pending=True)
    try:
        text = _last_message(governor, child_sid)
    except ChildRefused as exc:
        # the turns could not be read: the child is not ended on a refusal
        return dict(body, state="opened", unreadable=exc.code)
    import turns
    still_open, _why = turns._open_dependencies(governor, child_sid)
    if still_open is None:
        # unreadable is held, never ended: the child stays open and is named
        return dict(body, state="opened", unreadable="adapter_unknown",
                    detail="the child's dependencies cannot be read")
    if still_open:
        # a child whose own child — or the live process on its own lease — still
        # runs is not done: its row stays open, its parent is not told, and its
        # slot and lease stay (GOV-2 R23). One function answers it for the
        # closer and for the turn (AG-5)
        return dict(body, state="opened", children=list(still_open))
    where = _write_message(governor, body, text)
    parent = governor.store().connection().execute(
        "SELECT * FROM sessions WHERE sid=?", (body["parent_sid"],)).fetchone()
    notice = {"state": "delivered"}
    if parent is not None:
        try:
            notice = _tell_parent(
                governor, parent,
                dict(body, outcome=(text or "")[:400], message_file=where), at,
                _policy(governor), done=True)
        except ChildRefused as exc:
            notice = {"state": "refused", "code": exc.code,
                      "detail": exc.detail}
    ended = _end_child(governor, key, dict(body, message_file=where,
                                           outcome=(text or "")[:400]), at,
                       code="child_done", outcome=(text or "")[:400])
    ended["notice"] = notice
    _note(governor.store(), governor.store().connection(), key, ended, at)
    return ended


def _stalled(governor, body, record, at, report):
    """A running child whose progress stands still: one page, never a restart."""
    import dispatch
    import liveness
    progress = getattr(record, "updated_at", None)
    if isinstance(progress, bool) or not isinstance(progress, (int, float)):
        return None
    now_s = clock.epoch(at or clock.now())
    if now_s is None:
        return None
    last = float(progress) / 1000.0
    turn = liveness.Turn(lane=str(body.get("lane") or ""),
                         turn_id=str(body.get("child_sid") or ""),
                         started_at=last, last_progress_at=last)
    flag = liveness.flag(turn, now_s)
    if flag is None:
        return None
    return dispatch.page_condition(
        governor, report, "child_missed_progress",
        [("lane", str(body.get("lane") or "")),
         ("child", str(body.get("child_sid") or "")),
         ("since", int(progress))],
        "The governor has seen no progress from a child session for %d s (its "
        "window is %d s): the child is watched, not restarted."
        % (int(flag["silent_s"]), int(flag["window_s"])), at)


def _last_message(governor, child_sid):
    """The child's last turn, as text (the host's own read; empty when none)."""
    try:
        turns = governor.host.turns(child_sid)
    except Exception as exc:                     # noqa: BLE001 - by its own words
        raise ChildRefused(
            "child_turns_unreadable",
            "the child's turns cannot be read: %s"
            % (getattr(exc, "code", None) or type(exc).__name__,)) from None
    if isinstance(turns, (list, tuple)):
        items = list(turns)
    else:
        items = list(getattr(turns, "turns", None)
                     or getattr(turns, "items", ()) or ())
    if not items:
        return ""
    last = items[-1]
    parts = []
    own = last.get("text") if isinstance(last, dict) else \
        getattr(last, "text", None)
    if own:
        parts.append(str(own))
    inner = last.get("items") if isinstance(last, dict) else \
        getattr(last, "items", None)
    for item in inner or ():
        text = item.get("text") if isinstance(item, dict) else \
            getattr(item, "text", None)
        if text:
            parts.append(str(text))
    return "\n".join(parts)


def _write_message(governor, body, text):
    """The child's last message, in a file beside its parent's order."""
    if not str(text or "").strip():
        text = "(the host kept no text from this child's last turn)\n"
    import os
    import lane_order
    path = lane_order.folder(governor.config, _ticket_of(governor, body)) \
        / ("child-%s.md" % (body.get("child_sid"),))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".md.tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(str(temporary), str(path))
    return str(path)


def _ticket_of(governor, body):
    """The parent's ticket, as the lane's order folder names it."""
    parent = governor.store().connection().execute(
        "SELECT lane FROM sessions WHERE sid=?", (body.get("parent_sid"),)
    ).fetchone()
    lane = str((parent["lane"] if parent is not None else None)
               or body.get("lane") or "")
    for document in getattr(governor, "targets", ()) or ():
        if isinstance(document, dict) and str(document.get("lane")) == lane:
            return str(document.get("tracker_ticket") or "")
    return lane.replace("/", "-")


def _send_order(governor, child_sid, order, policy):
    """The child's own prompt: its order, scanned, under its own id, read back."""
    _scanned("child order to %s" % (child_sid,), order, policy)
    prompt_id = "child-order-%s" % (child_sid,)
    import dispatch
    ok, sent = dispatch.touched(governor, child_sid, prompt_id, "child_order",
                                order, governor.host.prompt)
    if not ok:
        raise ChildRefused("child_order_unsent",
                           "the child cannot be told its order: %s"
                           % (sent.code,))
    return {"state": getattr(sent, "state", "unknown"), "prompt_id": prompt_id,
            "detail": getattr(sent, "detail", "")}


def _tell_and_note(governor, conn, key, parent, opened, at, policy):
    """The word to the parent, recorded as its own step, never as the child's."""
    try:
        notice = _tell_parent(governor, parent, opened, at, policy)
    except ChildRefused as exc:
        notice = {"state": "refused", "code": exc.code, "detail": exc.detail}
    _note(governor.store(), conn, key, dict(opened, notice=notice,
                                            at=clock.now(at)), at)
    return notice


def _order_of(payload, governor=None, parent=None):
    """The child's order: the text, or a brief **inside the parent's folder**.

    A lane may only hand on what it may read: the brief is resolved (no link
    out), required to sit under the parent's own working folder, and its size is
    checked before a byte is read.
    """
    order = str(payload.get("order") or "")
    brief = payload.get("brief")
    path = None
    if brief:
        path = _inside_parent_folder(governor, parent, str(brief))
        order = _read_bounded(path)
    return order, path


BRIEF_LIMIT = 64 * 1024


def _inside_parent_folder(governor, parent, named):
    """The brief's real path, under the parent's folder and nowhere else."""
    import os
    import lane_workspace
    try:
        answer = lane_workspace.folder_of(governor, str(parent["lane"]))
        folder = str(answer["path"])
    except Exception as exc:                     # noqa: BLE001 - named below
        raise ChildRefused("child_brief_outside",
                           "the parent's folder cannot be read: %s"
                           % (getattr(exc, "code", None) or exc,)) from None
    root = os.path.normcase(os.path.realpath(folder))
    real = os.path.normcase(os.path.realpath(named))
    if real != root and not real.startswith(root + os.sep):
        raise ChildRefused(
            "child_brief_outside",
            "%s is not inside the parent's own folder %s: a lane hands on what "
            "it may read, and nothing else" % (named, folder))
    return real


def _read_bounded(path):
    """The brief, refused by size before it is read."""
    import os
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise ChildRefused("child_brief_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None
    if size > BRIEF_LIMIT:
        raise ChildRefused("child_brief_too_large",
                           "the brief is %d bytes, over %d"
                           % (size, BRIEF_LIMIT))
    try:
        with open(path, encoding="utf-8-sig") as handle:
            return handle.read(BRIEF_LIMIT)
    except OSError as exc:
        raise ChildRefused("child_brief_unreadable",
                           "%s: %s" % (type(exc).__name__, exc)) from None


def _scanned(call, text, policy):
    try:
        outbound_scan.require_allowed("write", call, body=text, policy=policy)
    except outbound_scan.OutboundRefused as exc:
        raise ChildRefused("child_scan_refused",
                           "the text is not allowed to leave: %s"
                           % (exc.reason,)) from None


# -- the parent -------------------------------------------------------------

def _parent(conn, payload):
    """The parent's session row: a session id, a lane, or the run's assignment."""
    named = payload.get("parent") or payload.get("session") or ""
    named = str(named).strip()
    if not named:
        raise ChildRefused("child_parent_unknown",
                           "the request names no parent")
    row = conn.execute("SELECT * FROM sessions WHERE sid=?", (named,)).fetchone()
    if row is not None:
        return row
    import session_host
    row = session_host.lane_session(conn, named)
    if row is not None:
        return row
    # an assignment id: the mint's own record names the run, and the run the
    # session it was bound to
    mine = conn.execute(
        "SELECT payload FROM events WHERE entity_type='assignment_start' "
        "ORDER BY seq DESC").fetchall()
    for one in mine:
        try:
            body = json.loads(one["payload"] or "{}")
        except ValueError:
            continue
        if str(body.get("assignment_id") or "") != named:
            continue
        run = conn.execute("SELECT session_id FROM runs WHERE id=?",
                           (str(body.get("run_id") or ""),)).fetchone()
        if run is not None and run["session_id"]:
            row = conn.execute("SELECT * FROM sessions WHERE sid=?",
                               (run["session_id"],)).fetchone()
            if row is not None:
                return row
    raise ChildRefused("child_parent_unknown",
                       "no session, lane or assignment %r is on record"
                       % (named,))


def _live(governor, row):
    """The parent is a live, bound session of its lane — read, never assumed."""
    host = getattr(governor, "host", None)
    if host is None:
        raise ChildRefused("child_parent_closed",
                           "there is no host, so no parent can be shown live")
    try:
        record = host.session(row["sid"])
    except ifc.InterfaceRefused as exc:
        raise ChildRefused("child_parent_closed",
                           "the parent session cannot be read: %s"
                           % (exc.detail or exc.code,)) from None
    state = str(getattr(record, "state", None) or "")
    if state not in ("bound", "active", "running", "idle", ""):
        raise ChildRefused("child_parent_closed",
                           "the parent session is %r, not a live lane"
                           % (state,))
    if str(row["state"] or "") not in ("bound", "imported", "active"):
        raise ChildRefused("child_parent_closed",
                           "the parent's row is %r, not a bound session"
                           % (row["state"],))
    return record


# -- the intent, before anything is made ------------------------------------

def intent_id(parent_sid, purpose, order):
    """One child per parent, purpose and order text: the intent's own id."""
    digest = hashlib.sha256(("%s|%s" % (purpose, order)).encode(
        "utf-8", "surrogatepass")).hexdigest()[:16]
    return "child:%s:%s" % (parent_sid, digest)


def _recorded(conn, key):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1", (ENTITY, key)).fetchone()
    if row is None:
        return None
    try:
        body = json.loads(row["payload"] or "{}")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _note(store, conn, key, body, at=None):
    previous = store.current_revision(conn, ENTITY, key)
    store.append(conn, ifc.Event(
        event_id="%s:%s:%d" % (ENTITY, key, previous + 1), kind="decision",
        entity_type=ENTITY, entity_id=key, at=clock.now(at),
        actor="governor", actor_role="governor",
        payload=body), previous)


def open_children(conn, parent_sid):
    """The children of this session that are still open, of **any depth**.

    A child is closed in every state the shipped closers write (`END_STATES`):
    one list, asked once here. The walk is by `parent_sid`, not by the
    intermediate's state: a grandchild whose own parent was closed is still a
    child of this session (GOV-2 R23: the wrapper's exit is not completion).
    """
    marks = ", ".join("?" for _one in END_STATES)
    rows = conn.execute(
        "WITH RECURSIVE tree(sid) AS ("
        " SELECT sid FROM sessions WHERE %s = ?"
        " UNION"
        " SELECT one.sid FROM sessions one JOIN tree"
        "   ON one.%s = tree.sid"
        ") SELECT s.* FROM sessions s JOIN tree ON s.sid = tree.sid"
        " WHERE s.state NOT IN (%s)"
        % (LINK, LINK, marks),
        (str(parent_sid),) + END_STATES).fetchall()
    return [{"sid": row["sid"], "name": row["name"], "state": row["state"]}
            for row in rows]


# -- the verb ---------------------------------------------------------------

def _policy(governor):
    import planner
    policy = planner.project_of(governor).get("data_policy")
    if not isinstance(policy, dict) or not policy:
        raise ChildRefused("child_no_scan",
                           "the project names no data_policy, so no order and "
                           "no word to the parent leaves the governor")
    return policy


def _not_held(governor, lane, ticket):
    """A lane under a hold starts nothing, and a child is a start (GOV-3)."""
    import hold_eval
    try:
        holds = hold_eval.active(governor.register())
    except hold_eval.HoldRefused as exc:
        raise ChildRefused("child_hold",
                           "the holds cannot be read: %s" % (exc.detail,)) from None
    held = hold_eval.gating(holds, lane=lane, ticket=ticket,
                            action="dispatch")
    if held is not None:
        raise ChildRefused("child_hold",
                           "the lane is under a hold (%s)"
                           % (getattr(held, "hold_id", None),))


def _abandon(governor, lease_id, lane):
    """The slot goes back when the child did not land (the lease's own owner)."""
    try:
        governor.leases().release(lease_id, "governor/%s" % (str(lane).strip("/"),))
    except Exception:                            # noqa: BLE001 - best effort
        pass


def _tell_parent(governor, parent, body, at=None, policy=None, done=False):
    """The parent hears the child's id — or, at the end, what it did."""
    if done:
        text = ("Your child session `%s` has finished: %s\n"
                "Its last message is in `%s`. The governor closed it and gave "
                "its slot back.\n"
                % (body.get("child_sid"),
                   (str(body.get("outcome") or "").strip().splitlines() or
                    ["(no text)"])[0][:300],
                   body.get("message_file") or "(no file)"))
    else:
        text = ("A child session is open for your lane: `%s` (`%s`), for: %s.\n"
                "Its order is the one you gave; do not start a session "
                "yourself.\n"
                % (body.get("child_sid"), body.get("name"),
                   body.get("purpose")))
    try:
        outbound_scan.require_allowed("write", "child notice", body=text,
                                      policy=policy or {})
    except outbound_scan.OutboundRefused as exc:
        raise ChildRefused("child_scan_refused",
                           "the word to the parent is not allowed to leave: %s"
                           % (exc.reason,)) from None
    prompt_id = ("child-done-%s" if done else "child-%s") \
        % (body.get("child_sid"),)
    import dispatch
    ok, sent = dispatch.touched(
        governor, parent["sid"], prompt_id,
        "child_done" if done else "child_notice", text, governor.host.prompt)
    if not ok:
        raise ChildRefused("child_parent_uninformed",
                           "the parent cannot be told: %s" % (sent.code,))
    return {"state": getattr(sent, "state", "unknown"), "prompt_id": prompt_id}


def _guarded(function, *args, **kwargs):
    """One boundary: a failure is named, an interrupt passes."""
    try:
        return True, function(*args, **kwargs)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:                     # noqa: BLE001 - one named failure
        code = getattr(exc, "code", None)
        return False, ifc.InterfaceRefused(
            INTERFACE, code if code in ifc.CODES else ifc.ADAPTER_UNKNOWN,
            str(exc)[:300])
