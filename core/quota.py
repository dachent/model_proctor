#!/usr/bin/env python3
"""quota — class quotas and the disk floor (STO-1, GOV-6; 5.1 R9 row).

Two decisions, both taken from *injected* readings so the test never depends on
this workstation's disk:

  * a **governor write** into a governor-written class (custody) is refused at
    the write when it would take the class over its cap;
  * one **tick** turns the current class usage and free space into "dispatch
    continues" or "dispatch pauses", naming every term that paused it, and ends
    the lease of an agent-written class that is over its cap (plan 3.4: an
    overage pauses dispatch and ends the lease).

The 50 GB floor is inclusive: at or below it the disk term is 0, so dispatch
pauses in that tick (GOV-6, was STO-5).

S2 builds the dynamic cap meter on top of this module; the meter multiplies
`WORKTREE_LEASE_BYTES` and the free-space term into a slot count, and this is
the term that says whether the disk allows any slot at all.

Stdlib only, Python 3.10.
"""
import time

GB = 1024 ** 3

# Plan 3.4, the hard caps per class.
CLASS_CAPS = {
    "wt": 30 * GB,
    "cache": 5 * GB,
    "session": 5 * GB,
    "custody_run": 1 * GB,
    "custody_total": 20 * GB,
    "spool": 10 * 1024 ** 2,
}

GOVERNOR_CLASSES = ("custody_run", "custody_total", "spool")
AGENT_CLASSES = ("wt", "cache", "session")

# Plan 3.4 (GOV-6): below this free space the disk term is 0 and dispatch
# pauses; one worktree lease is 1.5 GB.
DISK_FLOOR = 50 * GB
WORKTREE_LEASE_BYTES = 1536 * 1024 ** 2

# Recorded with every decision: these numbers were given to the function, not
# measured from the volume here. The governor passes readings from its meter.
READING_SOURCE = "injected"


class QuotaRefused(PermissionError):
    """A write that would take a governed class over its hard cap."""

    def __init__(self, class_name, usage, extra, cap):
        self.class_name = class_name
        self.usage = usage
        self.extra = extra
        self.cap = cap
        super().__init__(f"{class_name} write refused: {usage} + {extra} "
                         f"exceeds the cap {cap}")


class TickDecision(object):
    """One tick's dispatch decision."""

    __slots__ = ("paused", "reasons", "ended_leases", "at", "reading_source")

    def __init__(self, paused, reasons, ended_leases, at):
        self.paused = paused
        self.reasons = tuple(reasons)
        self.ended_leases = tuple(ended_leases)
        self.at = at
        self.reading_source = READING_SOURCE

    def as_dict(self):
        return {"paused": self.paused, "reasons": list(self.reasons),
                "ended_leases": list(self.ended_leases), "at": self.at,
                "reading_source": self.reading_source}

    def __repr__(self):
        return (f"TickDecision(paused={self.paused!r}, "
                f"reasons={self.reasons!r}, "
                f"ended_leases={self.ended_leases!r})")


def _caps(caps):
    table = dict(CLASS_CAPS)
    if caps:
        table.update(caps)
    return table


def require_write(class_name, current_bytes, extra_bytes, caps=None):
    """Refuse a governor write that would exceed its class cap."""
    table = _caps(caps)
    if class_name not in table:
        raise KeyError(f"unknown storage class {class_name!r}; known: {sorted(table)}")
    cap = table[class_name]
    if current_bytes + extra_bytes > cap:
        raise QuotaRefused(class_name, current_bytes, extra_bytes, cap)
    return True


def lease_allowed(class_name, current_bytes, extra_bytes, caps=None):
    """A lease grant checks the cap before the work starts (plan 3.4)."""
    if class_name not in AGENT_CLASSES:
        raise KeyError(f"{class_name!r} is not an agent-written class")
    return require_write(class_name, current_bytes, extra_bytes, caps=caps)


def decide_tick(usage, free_bytes, caps=None, floor=DISK_FLOOR, at=None):
    """Turn one tick's readings into a dispatch decision.

    A reading that is missing is not zero: `free_bytes is None`, or a class the
    caller did not measure, pauses dispatch with the reading named (CTL-2's
    shape — an absent input is a failure, never a pass).
    """
    table = _caps(caps)
    reasons = []
    ended = []
    if free_bytes is None:
        reasons.append({"term": "reading_missing", "reading": "free_bytes"})
    elif free_bytes <= floor:
        reasons.append({"term": "disk_floor", "free_bytes": free_bytes,
                        "floor": floor})
    for class_name in AGENT_CLASSES:
        if class_name not in usage:
            reasons.append({"term": "reading_missing",
                            "reading": f"class:{class_name}"})
            continue
        used = usage[class_name]
        if used is None:
            reasons.append({"term": "reading_missing",
                            "reading": f"class:{class_name}"})
            continue
        if used > table[class_name]:
            reasons.append({"term": "class_quota", "class": class_name,
                            "usage": used, "cap": table[class_name]})
            ended.append(class_name)
    stamp = at if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")
    return TickDecision(bool(reasons), reasons, ended, stamp)
