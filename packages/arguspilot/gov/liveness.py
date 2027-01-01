#!/usr/bin/env python3
"""gov.liveness — progress, watches, and what a completion may stand on (GOV-2).

The governor asks four questions of a running lane, and each one has one answer
here so the tick and `status` read alike:

* **Is it moving?** A turn carries `last_progress_at`; a turn in progress whose
  last progress is five minutes old is flagged (`WINDOW_S`), and one at 4 min 59 s
  is not (GOV-2: the flag comes at five minutes or not at all).
* **Is it done?** A turn whose process ended is complete only when no child it
  started is still alive: a wrapper that exits while its child runs is not
  complete, and the child's liveness is the fact, never the wrapper's exit code.
* **May a "done" be read?** Only with its artifact: a status word is not
  evidence, and a claim that names no artifact, or names one that is not on
  disk, is refused (`RECEIPT_INCOMPLETE`).
* **What happens to a turn that ended with an open dependency?** If it has no
  watch, it is resumed **once**; a turn with a watch sleeps until the event, and
  a watch that dies silently still wakes its lane at its own deadline, because
  the deadline is on the row and not in the watcher's memory.

Times are floats the caller supplies (the tick's clock); nothing here reads a
clock, so a test drives five minutes without waiting. Python 3.10, stdlib only.
"""
import sys
from dataclasses import dataclass, replace
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import interfaces as ifc  # noqa: E402

INTERFACE = "gov.liveness"
#: GOV-2: in progress without progress for this long is flagged.
WINDOW_S = 300.0
#: One resume per turn: a second read of the same turn resumes nothing.
RESUMES = 1
#: GOV-3's limit (plan row 137, lesson 58): two resumed turns without a turn
#: that ended well, then the lane is held and paged once. One number for the
#: question streak and for the dependency resumes without progress.
GOV3_LIMIT = 2


class LivenessRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


@dataclass(frozen=True)
class Turn:
    """One turn of one lane, as the governor holds it."""

    lane: str
    turn_id: str
    started_at: float
    last_progress_at: float
    state: str = "running"          # running | ended
    ended_at: float = None
    open_dependencies: tuple = ()
    watch: "Watch" = None
    resumed: int = 0

    def moved(self, at):
        return replace(self, last_progress_at=float(at))

    def ended(self, at):
        return replace(self, state="ended", ended_at=float(at))


@dataclass(frozen=True)
class Watch:
    """A deadline on a row: it fires from the row, never from a live watcher.

    `deadline` is None when the row's time cannot be read: that is still a
    deadline the lane must be woken for, so it counts as passed and the caller
    names the row (GOV-2 R24).
    """

    lane: str
    deadline: float
    event: str = None               # the event it waits for, once seen
    watcher_alive: bool = True

    @property
    def seen(self):
        return bool(self.event)


def flag(turn, now):
    """The missed-progress page for one turn, or None (GOV-2, five minutes)."""
    if turn.state != "running":
        return None
    silent = float(now) - float(turn.last_progress_at)
    if silent < WINDOW_S:
        return None
    return {"page": "missed_progress", "lane": turn.lane,
            "turn_id": turn.turn_id, "silent_s": round(silent, 3),
            "window_s": WINDOW_S}


def complete(turn, alive_children=None):
    """True only for an ended turn with no living child (GOV-2's wrapper).

    `None` means the caller did not look the children up: that is UNKNOWN, and
    unknown is never "complete".
    """
    if alive_children is None:
        return None
    if turn.state != "ended":
        return False
    return not [one for one in alive_children if one]


def resume(turn, now, event_seen=False):
    """One resume for an ended turn with an open dependency and no watch.

    A watched turn waits for its event (its watch wakes its lane at the
    deadline), and a turn already resumed is not resumed again.
    """
    if turn.state != "ended":
        return None
    if not turn.open_dependencies:
        return None
    if turn.watch is not None and not turn.watch.seen:
        return None
    if event_seen:
        return None
    if turn.resumed >= RESUMES:
        return None
    return {"page": "turn_resumed", "lane": turn.lane, "turn_id": turn.turn_id,
            "resume": 1, "reason": "open_dependency",
            "dependencies": list(turn.open_dependencies)}


def watch_due(watches, now):
    """The watches whose deadline has passed without their event.

    `watcher_alive` is reported, not required: a watcher that died silently is
    exactly the case this row exists for, and the deadline still wakes the lane.
    A row whose deadline cannot be read counts as passed, and it says so: the
    lane is woken and the row is named, never a fault in the tick (GOV-2 R24).
    """
    due = []
    for watch in watches or ():
        if watch.seen:
            continue
        try:
            late = float(now) >= float(watch.deadline)
        except (TypeError, ValueError):
            late = True
        if not late:
            continue
        due.append({"page": "watch_deadline", "lane": watch.lane,
                    "deadline": watch.deadline,
                    "unreadable": watch.deadline is None,
                    "watcher_alive": bool(watch.watcher_alive)})
    return due


def state(*, dependencies=(), watch=None, resumed=(), streak=0, turn=None,
          now=None):
    """The turn's own answer, first of (GOV-2, one place's order).

    `dependencies` are the open ones read fresh (`None` is UNKNOWN: unreadable,
    never "none"), `watch` the newest live watch of the lane's own open session,
    `resumed` the dependencies its one resume was already spent on, `streak` the
    dependency turns without progress before the one in hand, and `turn` the
    kind of text the turn ended in (`question`, `counted`, `unreadable`, or
    absent for normal).

    The order is the clause's, and each answer is taken from those facts alone,
    never from why an earlier tick decided anything:

    1. an open dependency with a live watch — the lane sleeps, whatever the
       turn's text ends in;
    2. an open dependency without one — one resume per dependency; a dependency
       already resumed is a hold that stands while it is open, and the lane's
       resumes without progress are counted with GOV-3's limit, so a new child
       does not buy an endless run of them. A question after that resume is its
       own stall, answered by GOV-2's standing answer (its streak is bounded);
    3. a question, a claim or empty text — as before;
    4. a live watch with nothing else to answer — the lane sleeps: a watch is
       the lane's own wait, asked whether or not a dependency is open (AG-4).
       A watch whose deadline has passed is the wake itself, not a sleep: the
       turn's go-on and the watch's own reason are one wake (AG-11);
    5. normal.

    A standing hold of the lane's is `turns.lane_state`'s mark: the turn keeps
    this answer for the record and its streaks, and `held_by` says nothing wakes
    it.
    """
    if dependencies is None:
        return {"state": "unknown"}
    deps = [str(one) for one in dict.fromkeys(dependencies or ())]
    if deps:
        if watch is not None:
            late = watch_due([watch], float(now or 0.0))
            return {"state": "sleep", "watch": watch, "due": bool(late)}
        done = {str(one) for one in resumed or ()}
        fresh = [one for one in deps if one not in done]
        if not fresh:
            kind = str((turn or {}).get("kind") or "normal")
            if kind == "question":
                # the one resume for this dependency is spent, and the turn's
                # own stall is a question: GOV-2's standing answer is its answer
                # (GOV-3's question limit counts it), not a silent hold
                return {"state": "question"}
            return {"state": "stall", "dependency": sorted(deps)[0],
                    "why": ("the dependency %r was resumed once and has not "
                            "ended (GOV-3's limit: one resume per dependency); "
                            "the lane is held for the owner"
                            % (sorted(deps)[0],))}
        if int(streak or 0) >= GOV3_LIMIT:
            return {"state": "stall", "dependency": fresh[0],
                    "why": ("the lane has used GOV-3's limit of %d dependency "
                            "resumes without a turn that ended well (GOV-2 "
                            "R23); the dependency %r is open and the lane is "
                            "held for the owner"
                            % (GOV3_LIMIT, fresh[0]))}
        return {"state": "resume", "dependency": fresh[0]}
    kind = str((turn or {}).get("kind") or "normal")
    if kind == "question":
        return {"state": "question"}
    if kind == "counted":
        return {"state": "counted",
                "counts": dict((turn or {}).get("counts") or {})}
    if kind == "unreadable":
        return {"state": "unreadable"}
    if watch is not None and not watch_due([watch], float(now or 0.0)):
        # a live watch is the lane's own wait: it sleeps the turn whether or
        # not a dependency is open (GOV-2 R23, AG-4). A watch whose deadline
        # has passed is the wake itself, not a sleep: the turn's go-on and the
        # watch's own reason are one wake (AG-11)
        return {"state": "sleep", "watch": watch, "due": False}
    return {"state": "normal"}
