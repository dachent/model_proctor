#!/usr/bin/env python3
"""caps — the slot gate, the pause, the slot's own session and the writer lease.

GOV-6 and STO-2, in the shapes the tick and the session adapter need:

  * **`SlotGate`** is the gate the session adapter takes its slot through
    (`session_host.SlotGate`'s interface): `take(lane, session_id, agent, ttl,
    lease_id)` goes to `CapMeter.request_slot`, so the slot is taken **before**
    the create, and its refusal names the reading. A wake goes through the same
    gate, so a wake is a start;
  * **`rename_slot`** moves a slot from the start intent's key to the host
    session id in **one** `BEGIN IMMEDIATE` unit, as soon as the id is known (B7);
    the session row and the slot row then name one session;
  * **`release_idle`** frees the slot of an idle retained session and keeps the
    one whose activity cannot be read; a working session keeps its own;
  * **`pause`** is the disk floor and the per-class quota, in the same tick;
  * **`free_dead`** is the meter's own sweep;
  * **`remote_write`** is the one remote-write holder per repo.

Nothing here writes a slot row by hand: the meter and `core/lease_store.py` do.

Stdlib only, Python 3.10.
"""
import os
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import quota  # noqa: E402

INTERFACE = "Caps"
DEFAULT_SLOT_TTL = 900
#: A session activity that holds nothing. `running` is not one of them.
IDLE = ("idle", "completed", "interrupted")


class CapsRefused(RuntimeError):
    """A slot, a pause or a lease this module will not let through."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class SlotGate:
    """The session adapter's slot gate, answered by the cap meter (GOV-6)."""

    def __init__(self, meter):
        if meter is None:
            raise CapsRefused("SlotGate", ifc.POLICY_REFUSED,
                              "no cap meter, so no start could be counted")
        self.meter = meter

    def take(self, lane, session_id, agent=None, ttl_seconds=DEFAULT_SLOT_TTL,
             lease_id=None):
        """A start takes a slot; a wake reuses the one its session already holds."""
        for slot in self.meter._leases.held_slots():
            if str(slot.session_id).casefold() == str(session_id).casefold():
                return slot
            if lease_id:
                row = self.meter._leases._conn.execute(
                    "SELECT lease_id FROM slot_leases WHERE id=?",
                    (slot.slot_id,)).fetchone()
                if row is not None and row["lease_id"] == lease_id:
                    return slot
        try:
            slot = self.meter.request_slot(lane, session_id, agent, ttl_seconds)
        except ifc.InterfaceRefused as exc:
            raise ifc.InterfaceRefused(INTERFACE, "take_slot", exc.code,
                                       exc.detail) from None
        # one slot per session: a second held slot for the same session is a
        # fault, so the new one is given back and the take refuses
        same = [one for one in self.meter._leases.held_slots()
                if str(one.session_id).casefold() == str(session_id).casefold()]
        if len(same) > 1:
            self.meter._leases.release_slot(slot.slot_id, slot.session_id)
            raise ifc.InterfaceRefused(
                INTERFACE, "take_slot", ifc.LEASE_HELD,
                "one slot per session: %r already holds %d"
                % (session_id, len(same) - 1))
        return slot

    def release(self, slot_id, session_id):
        try:
            return self.meter._leases.release_slot(slot_id, session_id)
        except ifc.InterfaceRefused as exc:
            raise ifc.InterfaceRefused(INTERFACE, "release", exc.code,
                                       exc.detail) from None


def rename_slot(leases, slot_id, from_key, session_id):
    """The slot's own session, from the start intent's key to the host's id.

    One unit: the row is read and rewritten inside one `BEGIN IMMEDIATE`, so a
    kill leaves either the start intent's key or the session id, never half a
    rename, and the tick after it can finish the job from the row it finds.
    """
    for name, value in (("slot_id", slot_id), ("from_key", from_key),
                        ("session_id", session_id)):
        if not isinstance(value, str) or not value.strip():
            raise CapsRefused("rename_slot", ifc.ARGUMENT_MISSING,
                              "no %s" % name)
    conn = leases._conn
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT session_id, state FROM slot_leases "
                           "WHERE id=?", (slot_id,)).fetchone()
        if row is None or row["state"] != "held":
            raise CapsRefused("rename_slot", ifc.LEASE_NOT_HELD,
                              "the slot is not held")
        if str(row["session_id"]).casefold() == str(session_id).casefold():
            conn.execute("COMMIT")
            return {"slot_id": slot_id, "session_id": session_id,
                    "renamed": False}
        if str(row["session_id"]).casefold() != str(from_key).casefold():
            raise CapsRefused(
                "rename_slot", ifc.LEASE_INVALID,
                "the slot belongs to %r, not to the start intent %r"
                % (row["session_id"], from_key))
        changed = conn.execute(
            "UPDATE slot_leases SET session_id=? WHERE id=? AND state='held'",
            (session_id, slot_id))
        if changed.rowcount != 1:
            raise CapsRefused("rename_slot", ifc.LEASE_NOT_HELD,
                              "the slot moved under the rename")
        conn.execute("COMMIT")
    except CapsRefused:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    except Exception as exc:                    # noqa: BLE001 - one refusal
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise CapsRefused("rename_slot", ifc.SCHEMA_REFUSED,
                          "%s: %s" % (type(exc).__name__, exc)) from None
    return {"slot_id": slot_id, "session_id": session_id, "renamed": True}


def pause(reading, caps=None, floor=quota.DISK_FLOOR, at=None):
    """One tick's dispatch decision from the readings (STO-1/GOV-6)."""
    if reading is None:
        return quota.decide_tick({}, None, caps=caps, floor=floor, at=at)
    usage = {"wt": reading.get("wt_bytes"),
             "cache": reading.get("cache_bytes"),
             "session": reading.get("session_bytes")}
    return quota.decide_tick(usage, reading.get("free_bytes"), caps=caps,
                             floor=floor, at=at)


def release_idle(leases, read_activity, keep=(), window_seconds=None, now=None):
    """Free the slot of an idle retained session; keep an unreadable one's.

    `keep` names the sessions this tick will wake: their slot is not freed (a
    wake reuses the session's own slot), and the release never races the wake.

    N3: the K4 benefit of the doubt — an idle session whose turn is not shown
    yet — lasts only while its slot is **younger than the meter's window**
    (`window_seconds`, with `now`). After that an idle session with no turn is
    idle, or a session the governor never prompted would hold a slot for ever.
    """
    released, kept, named = [], [], []
    keep = {str(one).casefold() for one in keep or ()}
    for slot in leases.held_slots():
        if str(slot.session_id).casefold() in keep:
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id, "why": "woken this tick"})
            continue
        try:
            activity = read_activity(slot.session_id)
        except Exception as exc:               # noqa: BLE001 - unreadable is held
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id, "why": "unreadable",
                         "detail": "%s: %s" % (type(exc).__name__, exc)})
            continue
        view = _activity(activity)
        if view is None:
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id, "why": "unreadable",
                         "detail": "the activity is neither a mapping nor the "
                                   "adapter's Activity"})
            continue
        if view["state"] not in IDLE:
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id,
                         "why": view["state"] or "unknown"})
            continue
        if view["state"] == "idle" and view.get("reports_end") \
                and view.get("ended") is None and \
                slot_is_young(slot, now, window_seconds):
            # K4, while the window lasts: a session created or prompted whose
            # turn the host does not show yet is running, so its slot is not
            # idle's to give back
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id,
                         "why": "its turn is not shown yet"})
            continue
        if view["queued"]:
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id, "why": "queued"})
            continue
        try:
            after = leases.release_slot(slot.slot_id, slot.session_id)
        except ifc.InterfaceRefused as exc:
            named.append({"slot": slot.slot_id, "code": exc.code,
                          "detail": exc.detail})
            continue
        released.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id,
                         "state": getattr(after, "state", "released")})
    return {"released": released, "kept": kept, "named": named}


def slot_is_young(slot, now, window_seconds):
    """Is this slot younger than the meter's window at `now`? (K4, N3)

    The one place the window is applied to a slot's `taken_at`; the reading
    (`tick.reading_now`) and the release (`release_idle`) both come through it.
    A window that is absent or zero means "no window", and every slot is young.
    """
    if window_seconds is None or not window_seconds > 0:
        return True                        # no window named: keep the old rule
    taken = getattr(slot, "taken_at", None)
    try:
        import host_log
        moment = host_log.parse_time(str(taken or ""))
        current = host_log.parse_time(str(now or ""))
    except Exception:                      # noqa: BLE001 - unreadable is not young
        return False
    if moment is None or current is None:
        return False
    return (current - moment).total_seconds() < float(window_seconds)


def _activity(value):
    """The adapter's `Activity`, or a mapping, as one small dict; else None."""
    if isinstance(value, dict):
        state = value.get("activity", value.get("state"))
        return {"state": str(state or "").strip().lower(),
                "queued": bool(value.get("queued")),
                "ended": value.get("last_turn_outcome")}
    state = getattr(value, "activity", None)
    if state is None:
        return None
    return {"state": str(state).strip().lower(),
            "queued": bool(getattr(value, "queued", ())
                           or getattr(value, "turn", None)),
            "ended": getattr(value, "last_turn_outcome", None),
            "reports_end": hasattr(value, "last_turn_outcome")}


def free_dead(meter):
    """Free what is proven gone, then decide the cap (the meter's own tick)."""
    if meter is None:
        return {"state": "not_configured"}
    body = meter.tick()
    return {"state": "held", "decision": body.decision.as_dict(),
            "reclaimed": list(body.reclaimed),
            "released": [dict(row) for row in body.released],
            "held": [dict(row) for row in body.held],
            "unresolved": [dict(row) for row in body.unresolved]}


def remote_write(leases, repo, owner_id, processes, ttl=DEFAULT_SLOT_TTL):
    """The one remote-write holder for a repo; the second holder is refused."""
    try:
        return leases.acquire_remote_write(repo, owner_id, processes, ttl)
    except ifc.InterfaceRefused as exc:
        raise CapsRefused("remote_write", exc.code,
                          "%r already has a holder, or the store is busy: %s"
                          % (repo, exc.detail or exc.code)) from None
