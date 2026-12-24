#!/usr/bin/env python3
"""caps — the dynamic cap's slots, the pause, and the one remote-write holder.

GOV-6 says what this module answers, and `core/cap_meter.py` owns the formula:

  * **a slot is taken before every start and before every wake** (`take_slot`,
    through `CapMeter.request_slot`): a retained session that is idle holds none,
    and waking it is a start, so the slot is taken first;
  * an **idle** retained session's slot is released (`release_idle`); a session
    whose activity **cannot be read keeps its slot** (unreadable is held, never
    "idle");
  * a slot whose session is **dead** is freed by the meter's own sweep
    (`free_dead` -> `CapMeter.tick` -> `LeaseStore.reclaim_slot`), and a slot the
    sweep cannot decide stays held and is named;
  * **per class quota and the disk floor pause dispatch in the same tick**
    (`pause` -> `quota.decide_tick`), with the reading named;
  * one **remote-write holder per repo** (`remote_write`), the second refused by
    the store.

Nothing here decides the formula and nothing here writes a slot row: every slot
is taken, released and reclaimed through `core/lease_store.py`'s public calls.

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
#: A session's activity states, as the adapter reports them (SES-1).
IDLE = ("idle", "completed", "interrupted")


class CapsRefused(RuntimeError):
    """A slot, a pause or a lease this module will not let through."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def take_slot(meter, lane, session_id, *, ttl=DEFAULT_SLOT_TTL, agent=None,
              now=None):
    """One slot, before a start or a wake; the meter's refusal names the reading."""
    if meter is None:
        raise CapsRefused("take_slot", ifc.POLICY_REFUSED,
                          "no cap meter is configured, so no start is counted "
                          "and none is allowed")
    try:
        return meter.request_slot(lane, session_id, agent, ttl, now=now)
    except ifc.InterfaceRefused as exc:
        raise CapsRefused("take_slot", exc.code, exc.detail) from None


def release(meter, leases, slot):
    """Give one slot back, by its own session id (the store's rule)."""
    try:
        return leases.release_slot(slot.slot_id, slot.session_id)
    except ifc.InterfaceRefused as exc:
        raise CapsRefused("release", exc.code, exc.detail) from None


def pause(reading, caps=None, floor=quota.DISK_FLOOR, at=None):
    """One tick's dispatch decision from the injected readings (STO-1/GOV-6).

    `reading` is `CapMeter.reading()`'s dict (or None). An absent reading is not
    zero: it pauses with the reading named, so a meter that stopped being fed
    stops dispatch in the same tick.
    """
    if reading is None:
        decision = quota.decide_tick({}, None, caps=caps, floor=floor, at=at)
        return decision
    usage = {"wt": reading.get("wt_bytes"),
             "cache": reading.get("cache_bytes"),
             "session": reading.get("session_bytes")}
    return quota.decide_tick(usage, reading.get("free_bytes"), caps=caps,
                             floor=floor, at=at)


def release_idle(leases, read_activity, *, at=None):
    """Release the slot of an idle retained session; keep an unreadable one's.

    `read_activity(session_id)` returns a mapping with `state` (one of `IDLE`,
    `working`, …) and optionally `queued`; it raises for a session the adapter
    cannot read. An unreadable activity is **held** (GOV-6 R20), never read as
    idle; a session that is working keeps its slot; a slot whose row cannot be
    read keeps it and is named.
    """
    released, kept, named = [], [], []
    for slot in leases.held_slots():
        try:
            activity = read_activity(slot.session_id)
        except Exception as exc:               # noqa: BLE001 - unreadable is held
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id, "why": "unreadable",
                         "detail": "%s: %s" % (type(exc).__name__, exc)})
            continue
        if not isinstance(activity, dict):
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id,
                         "why": "unreadable",
                         "detail": "the activity is not a mapping"})
            continue
        state = str(activity.get("state") or "").strip().lower()
        if state not in IDLE:
            kept.append({"slot": slot.slot_id, "lane": slot.lane,
                         "session_id": slot.session_id, "why": state or "unknown"})
            continue
        if activity.get("queued"):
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
                          "another holder of %r, or the store is busy: %s"
                          % (repo, exc.detail or exc.code)) from None
