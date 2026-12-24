#!/usr/bin/env python3
"""gov.stop — abort each queued prompt, then cancel children first, then read back.

GOV-4 has one shape and one order:

1. **Observe before the cancel.** For every session of the tree: the running
   turn, the queued prompts, and the processes the store recorded. A stop with
   none of the three observed is not a stop — it is an idle host read as quiet.
2. **Abort each queued prompt by id.** A queued prompt that outlives the cancel
   starts a new turn, and the stop would read quiet and not be.
3. **Cancel every session of the tree, children first.** A child that is
   cancelled after its parent can be re-woken by the parent's last act.
4. **Read back.** Idle, no queued prompt, and no recorded process alive. When
   that is not what comes back, the stop reports it and pages; it never claims
   quiet.

**Nothing the governor did not start is ever killed.** A target is a
`ProcessIdentity` (pid plus creation time, 4.3a item 6) and it is killed only
through the kill-on-close job the start put it in: `core/hooks_check.py`'s job
helpers, shared rather than copied (ruling R-S2-4, Q3). An image name would stop
every process of that image, and a plain number may be a reused pid or a Git
Bash job number — both are refused, and neither reaches a kill.

Python 3.10, stdlib only.
"""
import sys
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import hooks_check  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402

INTERFACE = "gov.stop"


class StopRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


def target(process):
    """The one shape a stop may name: a pid with its creation time."""
    if isinstance(process, ifc.ProcessIdentity):
        return process
    if isinstance(process, str):
        raise StopRefused("target", ifc.POLICY_REFUSED,
                          "a stop by image name would end every process of "
                          "that image, including ones the governor did not "
                          "start")
    if isinstance(process, bool) or not isinstance(process, int):
        raise StopRefused("target", ifc.REQUEST_INVALID,
                          "a stop names a process, not a value of this shape")
    raise StopRefused("target", ifc.REQUEST_INVALID,
                      "a bare number is refused: a reused pid and a Git Bash "
                      "job number both look like one, so only a pid with its "
                      "creation time is a process")


def alive(identity, creation_time=None, running=None):
    """The recorded process is still that process, and still running.

    A terminated process whose handle is still open answers `OpenProcess`, so
    the creation time alone would read a killed helper as alive; the store's
    own rule (`lease_store._running`: `WaitForSingleObject(0)`) is what decides,
    and unreadable counts as alive so a stop never claims quiet on doubt.
    """
    reader = creation_time or ifc.process_creation_time
    running = running or lease_store._running
    seen = reader(identity.pid)
    if seen is None or seen != identity.created_at:
        return False
    return running(identity.pid) is not False


def order(sessions):
    """The tree, children before their parent; a stable order for siblings."""
    rows = {one["sid"]: one for one in sessions or ()}
    children = {}
    roots = []
    for one in sessions or ():
        parent = one.get("parent_sid")
        if parent and parent in rows and parent != one["sid"]:
            children.setdefault(parent, []).append(one["sid"])
        else:
            roots.append(one["sid"])
    out, seen = [], set()

    def walk(sid):
        if sid in seen:
            return
        seen.add(sid)
        for child in sorted(children.get(sid, ())):
            walk(child)
        out.append(sid)

    for root in sorted(roots):
        walk(root)
    for sid in sorted(rows):
        walk(sid)
    return out


def _recorded(observed, sid):
    """The processes the store recorded for one session, as identities."""
    out = []
    for one in observed or ():
        if isinstance(one, dict):
            if one.get("sid") not in (None, sid):
                continue
            out.append(ifc.ProcessIdentity(int(one["pid"]),
                                           one.get("created_at")))
        else:
            out.append(target(one))
    return out


def stop(host, sessions, *, observed=(), kill_started=None, wait=None,
         wait_seconds=5.0):
    """The ordered stop and its read-back; `quiet` is the read-back's answer.

    `host` has `activity(sid)`, `abort(sid, prompt_id)` and `cancel(sid)` — the
    SessionHost adapter. `observed` is the process list the store recorded for
    the tree (rows or identities). `kill_started` kills the job the governor
    started; it is called once, after the cancels. `wait(seconds)` is the
    bounded wait the read-back gives a process the host's cancel has to end.
    """
    settled = order(sessions)
    if not settled:
        raise StopRefused("stop", ifc.ARGUMENT_MISSING,
                          "a stop names the tree it stops")
    before = {}
    aborted = []
    for sid in settled:
        state = host.activity(sid)
        before[sid] = {"turn": getattr(state, "turn", None),
                       "queued": list(getattr(state, "queued", ())),
                       "processes": [one.as_dict() for one in
                                     _recorded(observed, sid) if alive(one)]}
        for prompt_id in before[sid]["queued"]:
            host.abort(sid, prompt_id)
            aborted.append({"sid": sid, "prompt_id": prompt_id})
    for sid in settled:
        host.cancel(sid)
    killed = None
    if kill_started is not None:
        killed = bool(kill_started())
    if wait is not None:
        wait(wait_seconds)
    readback = {}
    for sid in settled:
        state = host.activity(sid)
        still = [one for one in _recorded(observed, sid) if alive(one)]
        readback[sid] = {"activity": getattr(state, "activity", ""),
                         "turn": getattr(state, "turn", None),
                         "queued": list(getattr(state, "queued", ())),
                         "processes": [one.as_dict() for one in still]}
    quiet = all(not one["turn"] and not one["queued"] and not one["processes"]
                for one in readback.values())
    report = {"settled": settled, "before": before, "aborted": aborted,
              "killed": killed, "readback": readback, "quiet": quiet}
    if not quiet:
        survivors = {sid: one for sid, one in readback.items()
                     if one["turn"] or one["queued"] or one["processes"]}
        raise StopRefused("readback", ifc.POLICY_REFUSED,
                          f"the stop is not quiet: {sorted(survivors)}; "
                          f"{report_kept(survivors)}")
    return report


def report_kept(survivors):
    """The names of what survived, so a page says what is still running."""
    parts = []
    for sid, one in sorted(survivors.items()):
        kept = []
        if one["turn"]:
            kept.append("a turn")
        if one["queued"]:
            kept.append("%d queued" % len(one["queued"]))
        if one["processes"]:
            kept.append("%d process(es)" % len(one["processes"]))
        parts.append(f"{sid}: " + ", ".join(kept))
    return "; ".join(parts)


# -- the process the governor started ---------------------------------------
def start(process):
    """Put a governor-started process in the kill-on-close job at its start.

    The job is `core/hooks_check.py`'s (one helper, shared with
    `core/definitional.py`); it carries no breakaway right, so a child cannot
    leave it to survive the stop.
    """
    if process is None:
        raise StopRefused("start", ifc.ARGUMENT_MISSING, "no process")
    hooks_check._join_job(process)
    return process


def kill_tree(process):
    """End a started process and every process in its job; True when it did."""
    if process is None:
        return False
    return bool(hooks_check._job_kill_tree(process))
