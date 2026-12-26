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
    """Every queued child is opened; every open one whose notice failed is told."""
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
        elif state == "opened" and \
                (body.get("notice") or {}).get("state") != "delivered":
            # the child stays open; the word to its parent is retried on its own
            out.append(_attempt(governor, key, body, at, report,
                                _notify_one))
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


def open_one(governor, key, body, at=None, report=None):
    """One queued intent: the lease, the create, the child's order, the row."""
    conn = governor.store().connection()
    parent = conn.execute("SELECT * FROM sessions WHERE sid=?",
                          (body["parent_sid"],)).fetchone()
    if parent is None:
        raise ChildRefused("child_parent_unknown",
                           "the parent's row is gone")
    record = _live(governor, parent)
    lane = str(parent["lane"] or body.get("lane") or "")
    policy = _policy(governor)
    order = str(body.get("order") or "")
    if report is not None:
        import dispatch
        room = dispatch.room_left(report, dispatch.planner_children(governor))
        if room is not None and room <= 0:
            raise ChildRefused("child_no_slot",
                               "the cap has no room for another lane")
    import dispatch
    lease_id = str(body.get("lease_id") or "")
    slot_key = str(body.get("slot_key") or "")
    if not lease_id:
        slot_key, lease = dispatch._lease(governor, lane, lane)
        lease_id = lease.lease_id
    _note(governor.store(), conn, key, dict(body, state="intent",
                                            lease_id=lease_id,
                                            slot_key=slot_key,
                                            at=clock.now(at)), at)
    try:
        # the child's own lane key names its parent and is not the lane's own:
        # a child that carried the lane would read as a second session of it
        child_lane = "%s/child" % (lane,)
        binding = governor.host.bind(
            child_lane, lease_id, slot_key, parent_sid=parent["sid"],
            parent_title=str(parent["name"] or ""), model=None,
            workspace_root=getattr(record, "cwd", None) or None)
    except ifc.InterfaceRefused as exc:
        _abandon(governor, lease_id, lane)
        raise ChildRefused("child_create_refused",
                           "%s: %s" % (exc.code, exc.detail or "")) from None
    state = str(getattr(binding, "state", "") or "")
    child_sid = getattr(binding, "session_id", None)
    if state != "done" or not child_sid:
        _abandon(governor, lease_id, lane)
        raise ChildRefused("child_create_refused",
                           "the host answered %r%s"
                           % (state, (" (%s)" % getattr(binding, "detail", ""))
                              if getattr(binding, "detail", None) else ""))
    row = conn.execute("SELECT * FROM sessions WHERE sid=?",
                       (str(child_sid),)).fetchone()
    name = str(row["name"]) if row is not None else ""
    # the slot the create took is renamed to the child, as a lane start does:
    # a slot that still names its key reads as a second session of the lane
    slot_id = getattr(binding, "slot_id", None)
    if slot_id:
        import caps
        try:
            caps.rename_slot(governor.leases(), slot_id,
                             getattr(binding, "slot_key", None) or slot_key,
                             str(child_sid))
        except ifc.InterfaceRefused as exc:
            _abandon(governor, lease_id, lane)
            raise ChildRefused("child_create_refused",
                               "the slot was not renamed: %s"
                               % (exc.detail or exc.code,)) from None
    # the child is told why it exists, before the row calls it open
    sent = _send_order(governor, str(child_sid), order, policy)
    opened = {"state": "opened", "parent_sid": parent["sid"],
              "child_sid": str(child_sid), "name": name, "lane": child_lane,
              "purpose": body.get("purpose"), "order": order,
              "lease_id": lease_id, "slot_key": slot_key,
              "prompt": sent, "at": clock.now(at)}
    _note(governor.store(), conn, key, opened, at)
    opened["notice"] = _tell_and_note(governor, conn, key, parent, opened, at,
                                      policy)
    opened["open_children"] = open_children(conn, parent["sid"])
    return opened


def _send_order(governor, child_sid, order, policy):
    """The child's own prompt: its order, scanned, under its own id, read back."""
    _scanned("child order to %s" % (child_sid,), order, policy)
    prompt_id = "child-order-%s" % (child_sid,)
    ok, sent = _guarded(governor.host.prompt, child_sid, order, prompt_id)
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
    """The children of this session that are still open (the close names them)."""
    rows = conn.execute("SELECT * FROM sessions WHERE %s=? AND state<>'ended'"
                        % (LINK,), (str(parent_sid),)).fetchall()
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


def _tell_parent(governor, parent, body, at=None, policy=None):
    """The parent hears the child's id, through the one outbound path."""
    text = ("A child session is open for your lane: `%s` (`%s`), for: %s.\n"
            "Its order is the one you gave; do not start a session yourself.\n"
            % (body.get("child_sid"), body.get("name"), body.get("purpose")))
    try:
        outbound_scan.require_allowed("write", "child notice", body=text,
                                      policy=policy or {})
    except outbound_scan.OutboundRefused as exc:
        raise ChildRefused("child_scan_refused",
                           "the word to the parent is not allowed to leave: %s"
                           % (exc.reason,)) from None
    prompt_id = "child-%s" % (body.get("child_sid"),)
    ok, sent = _guarded(governor.host.prompt, parent["sid"], text, prompt_id)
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
        return False, ifc.InterfaceRefused(
            INTERFACE, getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
            str(exc)[:300])
