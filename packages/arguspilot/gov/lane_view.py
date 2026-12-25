#!/usr/bin/env python3
"""lane_view — what each lane is, in one place, at the start of the tick (W1).

The ledger and the host's own listing are read once per tick, for every
configured lane **and** every lane that has a held lease, a held slot, an open
start intent or an unclosed session row. Every later stage takes its decision
from this answer, never from its own query.

The seven states, exactly one per lane:

| state | it means | what the tick may do |
|---|---|---|
| `NONE` | nothing known: no row, no lease, no slot, no intent | start (with a reason) |
| `STARTING` | an open start intent | settle it (W2); start nothing else for this lane |
| `RUNNING` | a session row the host holds, its turn busy | nothing |
| `IDLE` | a session row the host holds, its turn ended | wake only with a reason (W6) |
| `GONE` | a row whose session the host plainly does not have | free, page, re-create once (W3) |
| `ENDED` | a row the session-end pair closed | never wake or start again (W5) |
| `UNKNOWN` | the host could not be read, or two sessions carry one lane | start nothing, free nothing |

`UNKNOWN` is the answer to every exception: a listing that fails, a call that
raises, a host that answers with something this module does not understand. An
unreadable lane is never `NONE` (nothing known is not the same as nothing
there), and a slot or a lease is never freed on `UNKNOWN`.

Stdlib only, Python 3.10.
"""
import os
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402

INTERFACE = "LaneView"
NONE = "NONE"
STARTING = "STARTING"
RUNNING = "RUNNING"
IDLE = "IDLE"
GONE = "GONE"
ENDED = "ENDED"
UNKNOWN = "UNKNOWN"
STATES = (NONE, STARTING, RUNNING, IDLE, GONE, ENDED, UNKNOWN)
#: The states a wake may act on, and the one a start may act on.
WAKEABLE = (IDLE,)
STARTABLE = (NONE, GONE)


class View(NamedTuple):
    lane: str
    state: str
    session_id: str = None
    slot_id: str = None
    lease_id: str = None
    intent: str = None
    detail: str = None

    def as_dict(self):
        return {"lane": self.lane, "state": self.state,
                "session_id": self.session_id, "slot_id": self.slot_id,
                "lease_id": self.lease_id, "intent": self.intent,
                "detail": self.detail}


def _lanes(conn, configured):
    """Every lane to answer for: configured, leased, slotted, intending, rowned."""
    lanes = {str(one).strip() for one in configured or () if str(one).strip()}
    for row in conn.execute("SELECT scope FROM leases WHERE state='held' AND "
                            "kind='session'"):
        lanes.add(str(row["scope"]).rsplit("/", 2)[0])
    for row in conn.execute("SELECT lane, session_id FROM slot_leases WHERE "
                            "state='held'"):
        if row["lane"]:
            lanes.add(str(row["lane"]))
        else:
            lanes.add(str(row["session_id"]).rsplit("/", 2)[0])
    for row in conn.execute("SELECT entity_id FROM events WHERE "
                            "entity_type='start_intent'"):
        lanes.add(str(row["entity_id"]))
    for row in conn.execute("SELECT lane, name FROM sessions WHERE lane IS NOT "
                            "NULL"):
        lanes.add(str(row["lane"]))
    return sorted(one for one in lanes if one)


def _intent(conn, lane):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type='start_intent' AND "
        "entity_id=? ORDER BY seq DESC LIMIT 1", (lane,)).fetchone()
    if row is None:
        return None
    import json
    try:
        body = json.loads(row["payload"] or "{}")
    except ValueError:
        return {"state": "unreadable"}
    return body


def _session_rows(conn, lane):
    """The lane's rows, by its own name, its title or the lane part's title.

    The ruling names a row's lane `sprint/lane`; a row written before it may
    carry the lane part alone, so the tail of the name is read too.
    """
    rows = [dict(row) for row in conn.execute(
        "SELECT * FROM sessions WHERE lane=? OR lane=? OR name=? OR name LIKE ? "
        "ORDER BY rowid",
        (lane, str(lane).split("/")[-1], ">> " + lane,
         "%" + str(lane).split("/")[-1]))]
    if rows:
        return rows
    # the ledger's own link: the slot of this lane names its session
    for slot in conn.execute("SELECT session_id FROM slot_leases WHERE "
                             "lane=? AND state='held'", (lane,)):
        row = conn.execute("SELECT * FROM sessions WHERE sid=?",
                           (slot["session_id"],)).fetchone()
        if row is not None:
            rows.append(dict(row))
    return rows


def _slot_for(conn, lane, session_id=None):
    if session_id:
        row = conn.execute("SELECT * FROM slot_leases WHERE state='held' AND "
                           "session_id=?", (session_id,)).fetchone()
        if row is not None:
            return dict(row)
    return None


def _listing(host):
    """(the listing call, why it is missing): the host's own session list.

    This module carries its own copy of the rules: it reads the adapter's
    `list_sessions`, not a `lane_view` that another lane supplies (S7a-A's is
    withdrawn, and its `absent` can be wrong). A host with no listing is no
    listing, and every lane with a row is then UNKNOWN.
    """
    listing = getattr(host, "list_sessions", None)
    if not callable(listing):
        return None, "the adapter offers no listing"
    return listing, None


def _state_of(conn, lane, host, listing, sessions):
    intent = _intent(conn, lane)
    if isinstance(intent, dict) and intent.get("state") == "open":
        return View(lane, STARTING, intent=intent.get("lease_id"),
                    detail="an open start intent settles first")
    rows = sessions.get(lane) or []
    if listing is not None:
        try:
            found = listing()
        except Exception as exc:               # noqa: BLE001 - unknown, not absent
            return View(lane, UNKNOWN,
                        detail="the listing raised %s: %s"
                               % (type(exc).__name__, str(exc)[:200]))
    else:
        found = None
    for row in rows:
        sid = row["sid"]
        if row["state"] == "closed":
            return View(lane, ENDED, session_id=sid,
                        slot_id=(_slot_for(conn, lane, sid) or {}).get("id"),
                        detail="the session-end pair closed it")
        if row["state"] in ("missing", "unreadable"):
            return View(lane, GONE, session_id=sid,
                        detail="the row says %s" % row["state"])
    if found is None:
        if rows:
            return View(lane, UNKNOWN, session_id=rows[-1]["sid"],
                        detail="no listing, so a row counts as unread")
        return View(lane, NONE)
    titles = {}
    try:
        for one in found or ():
            title = getattr(one, "title", None) or (
                one.get("title") if isinstance(one, dict) else None)
            sid = getattr(one, "session_id", None) or (
                one.get("session_id") if isinstance(one, dict) else None)
            if title:
                titles.setdefault(title, []).append(sid)
    except Exception as exc:                   # noqa: BLE001 - unknown
        return View(lane, UNKNOWN,
                    detail="the listing is not a list of sessions: %s" % exc)
    mine = titles.get(">> " + lane if not lane.startswith(">>") else lane, [])
    if len(mine) > 1:
        return View(lane, UNKNOWN, detail="%d sessions carry the lane's title"
                                          % len(mine))
    if rows:
        row = rows[-1]
        sid = row["sid"]
        host_has = sid in mine or any(one == sid for one in mine)
        slot = _slot_for(conn, lane, sid)
        if not host_has:
            return View(lane, GONE, session_id=sid,
                        slot_id=(slot or {}).get("id"),
                        detail="the host does not list the row's session")
        return View(lane, IDLE if _idle(host, sid) else RUNNING, session_id=sid,
                    slot_id=(slot or {}).get("id"),
                    detail=None if _idle(host, sid) else "the turn is running")
    if mine:
        return View(lane, UNKNOWN, session_id=mine[0],
                    detail="the host lists a session the ledger does not hold")
    return View(lane, NONE)


def _idle(host, sid):
    """The session's activity is idle, read through the adapter; else not idle."""
    call = getattr(host, "session", None)
    if not callable(call):
        return False
    try:
        record = call(sid)
    except Exception:                          # noqa: BLE001 - not idle
        return False
    state = getattr(record, "activity", None)
    if state is None and isinstance(record, dict):
        state = record.get("activity")
    return str(state or "").lower() == "idle" and not getattr(record, "busy",
                                                              False)


def read(governor, configured=None):
    """{lane: View} for every lane to answer for; one read, one answer each."""
    conn = governor.store().connection()
    host = getattr(governor, "host", None)
    listing, why = _listing(host) if host is not None else (None, "no adapter")
    sessions = {}
    lanes = _lanes(conn, configured if configured is not None else ())
    for lane in lanes:
        sessions[lane] = _session_rows(conn, lane)
    out = {}
    for lane in lanes:
        if host is None:
            out[lane] = View(lane, UNKNOWN, detail=why or "no adapter")
            continue
        try:
            out[lane] = _state_of(conn, lane, host, listing, sessions)
        except Exception as exc:               # noqa: BLE001 - unknown, never NONE
            out[lane] = View(lane, UNKNOWN,
                             detail="the view raised %s: %s"
                                    % (type(exc).__name__, str(exc)[:200]))
    return out


def of(views, lane):
    """One lane's view; a lane the read did not name is UNKNOWN, never NONE."""
    return views.get(lane) or View(lane, UNKNOWN,
                                   detail="the read did not name this lane")
