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
    """A deadline on a row: it fires from the row, never from a live watcher."""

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


def require_artifact(claim, artifacts):
    """The artifact a "done" names, or a refusal (GOV-2: no status words).

    `claim` is the lane's row: `{"lane", "artifact"}`. `artifacts` maps the key
    the claim names to a path on disk; a claim that names nothing, or names
    something that is not there, is refused and its own word is never evidence.
    """
    if not isinstance(claim, dict):
        raise LivenessRefused("require_artifact", ifc.REQUEST_INVALID,
                              "a completion claim is an object")
    key = claim.get("artifact")
    if not key or not isinstance(key, str):
        raise LivenessRefused("require_artifact", ifc.RECEIPT_INCOMPLETE,
                              "the claim names no artifact; a status word is "
                              "not evidence")
    path = (artifacts or {}).get(key)
    if path is None:
        raise LivenessRefused("require_artifact", ifc.RECEIPT_INCOMPLETE,
                              f"no artifact is declared as {key!r}")
    if not Path(path).is_file():
        raise LivenessRefused("require_artifact", ifc.RECEIPT_INCOMPLETE,
                              f"the artifact {key!r} is not on disk")
    return {"artifact": key, "path": str(path)}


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


def watched_end(turn, now):
    """The tick's read of a watched turn: asleep until its deadline passes."""
    if turn.watch is None or turn.watch.seen:
        return None
    return watch_due([turn.watch], now)


def watch_due(watches, now):
    """The watches whose deadline has passed without their event.

    `watcher_alive` is reported, not required: a watcher that died silently is
    exactly the case this row exists for, and the deadline still wakes the lane.
    """
    due = []
    for watch in watches or ():
        if watch.seen:
            continue
        if float(now) < float(watch.deadline):
            continue
        due.append({"page": "watch_deadline", "lane": watch.lane,
                    "deadline": watch.deadline,
                    "watcher_alive": bool(watch.watcher_alive)})
    return due
