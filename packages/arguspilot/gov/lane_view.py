#!/usr/bin/env python3
"""lane_view — what each lane is, in one place, at the start of the tick (W1).

The ledger and the host's own lane view are read once per tick, for every
configured lane **and** every lane that has a held lease, a held slot, an open
start intent or a session row. Every later stage takes its decision from this
answer, never from its own query — the start, the settlement, the re-creation,
the wake and the slot's release.

The seven states, exactly one per lane:

| state | it means | what the tick may do |
|---|---|---|
| `NONE` | nothing known: no row, no lease, no slot, no intent | start (with a reason for a wake) |
| `STARTING` | an open start intent | settle it (W2); start nothing else for this lane |
| `RUNNING` | a session the host holds, its turn busy | nothing |
| `IDLE` | a session the host holds, its turn ended | wake only with a reason (W6) |
| `GONE` | a row whose session the host plainly does not have | free, page, re-create once (W3) |
| `ENDED` | a row the session-end pair closed | never wake or start again (W5) |
| `UNKNOWN` | the host could not be read, or two sessions carry one lane | start nothing, free nothing |

`UNKNOWN` is the answer to every exception: a call that raises, a host that
answers with something this module does not understand. A lane the host cannot
speak about is never `NONE` (nothing known is not the same as nothing there),
and a slot or a lease is never freed on `UNKNOWN`.

The host's answer is `SessionHost.lane_view(lane)` (S7a-A's seam): `found` with
one session, `absent` only after a complete listing, or `unknown`. This module
adds the ledger's side of the same question — the intent, the row, the close —
and never asks anything else.

Stdlib only, Python 3.10.
"""
import json
import os
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

INTERFACE = "LaneView"
NONE = "NONE"
STARTING = "STARTING"
RUNNING = "RUNNING"
IDLE = "IDLE"
GONE = "GONE"
ENDED = "ENDED"
UNKNOWN = "UNKNOWN"
STATES = (NONE, STARTING, RUNNING, IDLE, GONE, ENDED, UNKNOWN)
#: The states a wake may act on, and the ones a start may act on.
WAKEABLE = (IDLE,)
STARTABLE = (NONE,)
FOUND = "found"
ABSENT = "absent"
HOST_UNKNOWN = "unknown"


class View(NamedTuple):
    lane: str
    state: str
    session_id: str = None
    slot_id: str = None
    lease_id: str = None
    intent: str = None
    slot_key: str = None
    host: str = None
    activity: str = None
    row: str = None
    detail: str = None

    def as_dict(self):
        return {"lane": self.lane, "state": self.state,
                "session_id": self.session_id, "slot_id": self.slot_id,
                "lease_id": self.lease_id, "intent": self.intent,
                "slot_key": self.slot_key, "host": self.host,
                "activity": self.activity, "row": self.row,
                "detail": self.detail}


def _lanes(conn, configured):
    """Every lane to answer for: configured, leased, slotted, intending, rowned."""
    lanes = {str(one).strip() for one in configured or () if str(one).strip()}
    for row in conn.execute("SELECT scope FROM leases WHERE state='held' AND "
                            "kind='session'"):
        # a session lease's scope is `<full lane>/<one key>`; the lane is the
        # rest, so the last segment goes whatever the key looks like
        scope = str(row["scope"])
        lanes.add(scope.rsplit("/", 1)[0] if "/" in scope else scope)
    for row in conn.execute("SELECT lane FROM slot_leases WHERE state='held'"):
        if row["lane"]:
            lanes.add(str(row["lane"]))
    for row in conn.execute("SELECT entity_id FROM events WHERE "
                            "entity_type='start_intent'"):
        lanes.add(str(row["entity_id"]))
    for row in conn.execute("SELECT lane FROM sessions WHERE lane IS NOT NULL "
                            "AND parent_sid IS NULL"):
        lanes.add(str(row["lane"]))
    return sorted(one for one in lanes if one)


def intent(conn, lane):
    """The lane's latest start intent, as its payload, or None."""
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type='start_intent' AND "
        "entity_id=? ORDER BY seq DESC LIMIT 1", (lane,)).fetchone()
    if row is None:
        return None
    try:
        body = json.loads(row["payload"] or "{}")
    except ValueError:
        return {"state": "unreadable"}
    return body if isinstance(body, dict) else {"state": "unreadable"}


def _rows(conn, lane):
    """The lane's rows, newest last: its own name, the lane part, its title."""
    rows = [dict(row) for row in conn.execute(
        "SELECT * FROM sessions WHERE (lane=? OR lane=? OR name=?) "
        "AND parent_sid IS NULL "
        "ORDER BY rowid", (lane, str(lane).split("/")[-1], ">> " + lane))]
    if rows:
        return rows
    # the ledger's own link: a held slot of this lane names its session
    for slot in conn.execute("SELECT session_id FROM slot_leases WHERE "
                             "lane=? AND state='held'", (lane,)):
        row = conn.execute("SELECT * FROM sessions WHERE sid=?",
                           (slot["session_id"],)).fetchone()
        if row is not None:
            rows.append(dict(row))
    return rows


def _slot(conn, lane, session_id=None):
    if session_id:
        row = conn.execute("SELECT * FROM slot_leases WHERE state='held' AND "
                           "session_id=?", (session_id,)).fetchone()
        if row is not None:
            return dict(row)
    row = conn.execute("SELECT * FROM slot_leases WHERE state='held' AND "
                       "lane=? ORDER BY taken_at DESC LIMIT 1",
                       (lane,)).fetchone()
    return None if row is None else dict(row)


def host_view(host, lane):
    """The host's own answer for the lane, normalized; never raises."""
    call = getattr(host, "lane_view", None)
    if not callable(call):
        return {"state": HOST_UNKNOWN, "code": "no_lane_view",
                "detail": "the adapter offers no lane view"}
    try:
        answer = call(lane)
    except Exception as exc:                   # noqa: BLE001 - unknown, never absent
        return {"state": HOST_UNKNOWN, "code": type(exc).__name__,
                "detail": str(exc)[:300]}
    if not isinstance(answer, dict) or answer.get("state") not in (
            FOUND, ABSENT, HOST_UNKNOWN):
        return {"state": HOST_UNKNOWN, "code": "adapter_unknown",
                "detail": "the lane view is not the seam's answer"}
    return answer


def held_markers(conn):
    """The session ids whose marker cannot be read now, latest state each (Z1)."""
    latest = {}
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='marker' ORDER BY seq"):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("sid"):
            latest[body["sid"]] = body
    return {sid: body for sid, body in latest.items()
            if body.get("state") == "held"}


def pending_markers(governor):
    """The session ids a marker file names, readable or not (Z1).

    The file's own name is the evidence: `<sid>.json` in the ended folder means
    that session's process is gone, so its lane is closed even while the marker
    itself cannot be read. A lane never starts again on a moment's lock.
    """
    root = getattr(governor, "state", None)
    if not root:
        return set()
    folder = os.path.join(str(root), "ended")
    try:
        names = os.listdir(folder)
    except OSError:
        return set()
    return {name[:-5] for name in names
            if name.endswith(".json") and len(name) > 5}


def _state_of(conn, lane, host, pending=()):
    """One lane's state: the ledger's facts, then the host's own answer."""
    body = intent(conn, lane)
    rows = _rows(conn, lane)
    newest = rows[-1] if rows else None
    slot = _slot(conn, lane, newest["sid"] if newest else None)
    if isinstance(body, dict) and body.get("state") == "open":
        return View(lane, STARTING, intent=body.get("lease_id"),
                    slot_key=body.get("slot_key"),
                    slot_id=(slot or {}).get("id"),
                    row=(newest or {}).get("sid"),
                    lease_id=body.get("lease_id"),
                    detail="an open start intent settles first")
    if newest is not None and newest.get("state") == "closed":
        return View(lane, ENDED, session_id=newest["sid"],
                    slot_id=(slot or {}).get("id"),
                    row=newest["sid"], host=None,
                    detail="the session-end pair closed it")
    if newest is not None and newest["sid"] in pending:
        return View(lane, ENDED, session_id=newest["sid"],
                    slot_id=(slot or {}).get("id"), row=newest["sid"],
                    host=None,
                    detail="its end marker is in the ended folder; the close is "
                           "pending")
    if newest is not None:
        # a marker that names the session is evidence it ended, readable or
        # not: the lane never starts again while that close is pending (Z1)
        held = held_markers(conn).get(newest["sid"])
        if held is not None:
            return View(lane, ENDED, session_id=newest["sid"],
                        slot_id=(slot or {}).get("id"), row=newest["sid"],
                        host=None,
                        detail="its end marker is held open by another program "
                               "(%d tick(s))" % int(held.get("ticks") or 1))
    answer = host_view(host, lane)
    host_state = answer.get("state")
    if host_state == FOUND:
        sid = answer.get("session_id")
        row = next((one for one in reversed(rows) if one["sid"] == sid), None)
        if row is not None and row.get("state") in ("closed",):
            return View(lane, ENDED, session_id=sid, row=sid, host=FOUND,
                        slot_id=(slot or {}).get("id"),
                        detail="the row of the host's session says closed")
        activity = str(answer.get("activity") or "").strip().lower()
        return View(lane, IDLE if activity in ("idle", "completed",
                                               "interrupted")
                    else RUNNING,
                    session_id=sid, row=(row or {}).get("sid") or sid,
                    slot_id=(_slot(conn, lane, sid) or {}).get("id"),
                    host=FOUND, activity=activity or None,
                    detail=None if activity else "the host names no activity")
    if host_state == HOST_UNKNOWN:
        return View(lane, UNKNOWN, session_id=(newest or {}).get("sid"),
                    slot_id=(slot or {}).get("id"),
                    row=(newest or {}).get("sid"), host=HOST_UNKNOWN,
                    detail=str(answer.get("detail") or
                               answer.get("code") or "the host cannot say"))
    # the host plainly does not have the lane's session
    if newest is None:
        if rows:
            return View(lane, UNKNOWN, row=rows[-1]["sid"], host=ABSENT,
                        detail="a row without a session, and no live one")
        return View(lane, NONE, host=ABSENT, slot_id=(slot or {}).get("id"))
    if newest.get("state") == "missing":
        return View(lane, NONE, row=newest["sid"], host=ABSENT,
                    slot_id=(slot or {}).get("id"),
                    detail="the row is known missing, so the lane may start again")
    return View(lane, GONE, session_id=newest["sid"], row=newest["sid"],
                slot_id=(slot or {}).get("id"), host=ABSENT,
                detail="the host does not have the row's session")


def read(governor, configured=None):
    """{lane: View} for every lane to answer for; one read, one answer each."""
    conn = governor.store().connection()
    host = getattr(governor, "host", None)
    pending = pending_markers(governor)
    lanes = _lanes(conn, configured if configured is not None else ())
    out = {}
    for lane in lanes:
        if host is None:
            out[lane] = View(lane, UNKNOWN, detail="no session adapter")
            continue
        try:
            out[lane] = _state_of(conn, lane, host, pending)
        except Exception as exc:               # noqa: BLE001 - unknown, never NONE
            out[lane] = View(lane, UNKNOWN,
                             detail="the view raised %s: %s"
                                    % (type(exc).__name__, str(exc)[:200]))
    return out


def of(views, lane):
    """One lane's view; a lane the read did not name is UNKNOWN, never NONE."""
    return views.get(lane) or View(lane, UNKNOWN,
                                   detail="the read did not name this lane")
