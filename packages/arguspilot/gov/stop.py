#!/usr/bin/env python3
"""gov.stop — abort each queued prompt, then cancel children first, then read back.

GOV-4 has one shape, one order, and one answer to "quiet":

1. **Observe before the cancel.** For every session of the tree: whether the read
   succeeded, the turn it names, the queued prompts, and the processes the store
   recorded. A stop with no observation is an idle host read as quiet.
2. **Abort each queued prompt by id.** The host's cancel starts the next queued
   prompt as a new turn (S3's finding 1), so a queue that outlives the cancel is
   work that outlives the stop.
3. **Cancel every session of the tree, children first**, `include_background`.
4. **Read back.** Quiet means **every session was read successfully and is idle**
   (a failed read is never quiet) **and nothing is left of any started tree** —
   the job the start put it in, and the recorded tree by pid and creation time.
   A 404 counts as stopped only when a read confirms the session is gone.

**A stop goes on.** Each step's failure is recorded and the stop continues with
the rest; the report names all of them, and `quiet` is False while any failure
stands. Nothing is retried silently.

**Nothing the governor did not start is ever killed.** A target is a
`ProcessIdentity` (pid plus creation time, 4.3a item 6) or a process this module
started; an image name and a bare number (a reused pid, a Git Bash job number)
are refused before any kill. A started process is created **suspended**, put in
`core/hooks_check.py`'s kill-on-close job, proven to be in it, and only then
resumed — so no child of it can run outside the job.

Python 3.10, stdlib only.
"""
import ctypes
import sys
import time
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import hooks_check  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402

INTERFACE = "gov.stop"
CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_QUERY = 0x0004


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
    own rule (`lease_store._running`: `WaitForSingleObject(0)`) decides, and
    unreadable counts as alive so a stop never claims quiet on doubt.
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


def _outcome_state(result):
    state = getattr(result, "state", None)
    return state if state in ("done", "not_done", "unknown") else "unknown"


def stop(host, sessions, *, observed=(), kill_started=None, wait=None,
         wait_seconds=5.0):
    """The ordered stop; `quiet` is the read-back's answer, never a guess.

    `host` is the SessionHost adapter (`session`, `prompts`, `abort`, `cancel`).
    `observed` is the process list the store recorded for the tree (rows or
    identities). `kill_started()` ends the jobs of the processes the governor
    started and returns their process handles' verdicts. `wait(seconds)` is the
    bounded wait before the read-back; it defaults to a real wait of
    `wait_seconds`, because a helper still exiting must not fail an honest stop.
    """
    settled = order(sessions)
    if not settled:
        raise StopRefused("stop", ifc.ARGUMENT_MISSING,
                          "a stop names the tree it stops")
    failures = []
    before = {}
    aborted = []
    for sid in settled:
        try:
            record = host.session(sid)
            queue = host.prompts(sid)
        except Exception as exc:                     # one bad session, not all
            if getattr(exc, "code", None) == ifc.KEY_LOOKUP_MISSING:
                before[sid] = {"read": "gone", "turn": None, "queued": None,
                               "processes": []}
                continue
            failures.append({"sid": sid, "step": "observe",
                             "why": f"{type(exc).__name__}: {exc}"})
            before[sid] = {"read": "failed", "turn": None, "queued": None,
                           "processes": [one.as_dict() for one in
                                         _recorded(observed, sid)
                                         if alive(one)]}
            continue
        before[sid] = {"read": "ok", "turn": record.activity,
                       "last_turn_outcome": record.last_turn_outcome,
                       "queued": list(queue.queued),
                       "processes": [one.as_dict() for one in
                                     _recorded(observed, sid) if alive(one)]}
        for prompt_id in list(getattr(queue, "queued", ())):
            result = host.abort(sid, prompt_id)
            state = _outcome_state(result)
            aborted.append({"sid": sid, "prompt_id": prompt_id, "state": state})
            if state == "not_done":
                failures.append({"sid": sid, "step": "abort",
                                 "prompt_id": prompt_id,
                                 "why": getattr(result, "detail", "")})
    for sid in settled:
        result = host.cancel(sid)
        state = _outcome_state(result)
        if state != "not_done":
            continue
        gone = False
        try:                                   # a gone session is stopped when
            host.session(sid)                  # the read says it is gone
        except Exception as exc:
            gone = getattr(exc, "code", None) == ifc.KEY_LOOKUP_MISSING
        if not gone:
            failures.append({"sid": sid, "step": "cancel",
                             "why": getattr(result, "detail", "")})
    killed = None
    if kill_started is not None:
        try:
            killed = kill_started()
        except Exception as exc:
            killed = None
            failures.append({"step": "job", "why": f"{type(exc).__name__}: {exc}"})
        if killed is False:
            failures.append({"step": "job",
                             "why": "the job kill did not end the tree"})
    if wait is not None:
        wait(wait_seconds)
    else:
        time.sleep(wait_seconds)
    readback = {}
    for sid in settled:
        try:
            record = host.session(sid)
            queue = host.prompts(sid)
        except Exception as exc:
            if getattr(exc, "code", None) == ifc.KEY_LOOKUP_MISSING:
                readback[sid] = {"read": "gone"}
                continue
            readback[sid] = {"read": "failed", "why": f"{type(exc).__name__}: "
                                                      f"{exc}"}
            failures.append({"sid": sid, "step": "readback",
                             "why": readback[sid]["why"]})
            continue
        still = [one for one in _recorded(observed, sid) if alive(one)]
        readback[sid] = {"read": "ok", "activity": record.activity,
                         "turn": record.activity,
                         "queued": list(queue.queued),
                         "processes": [one.as_dict() for one in still]}
    quiet = (not failures
             and all((one["read"] == "gone")
                     or (one["read"] == "ok" and one.get("activity") == "idle"
                         and not one.get("queued") and not one.get("processes"))
                     for one in readback.values()))
    report = {"settled": settled, "before": before, "aborted": aborted,
              "killed": killed, "readback": readback, "quiet": quiet,
              "failures": failures}
    if not quiet:
        raise StopRefused("readback", ifc.POLICY_REFUSED,
                          f"the stop is not quiet: {report_kept(report)}")
    return report


def report_kept(report):
    """What is still standing, so a page says it and not "not quiet"."""
    parts = []
    for what in report.get("failures") or ():
        parts.append(f"{what.get('sid') or ''} {what['step']}: {what.get('why')}")
    for sid, one in sorted((report.get("readback") or {}).items()):
        if one["read"] != "ok":
            parts.append(f"{sid}: its read failed")
            continue
        kept = []
        if one.get("activity") != "idle":
            kept.append(f"activity {one.get('activity')!r}")
        if one.get("queued"):
            kept.append("%d queued" % len(one["queued"]))
        if one.get("processes"):
            kept.append("%d process(es)" % len(one["processes"]))
        if kept:
            parts.append(f"{sid}: " + ", ".join(kept))
    return "; ".join(parts) or "no observation"


# -- the process the governor started ---------------------------------------
def start(argv, **kwargs):
    """Start a process **suspended**, join it to the kill-on-close job, verify
    it is in it, and only then let it run.

    A child created before the join would not be in the job; starting suspended
    removes that window entirely. A join that cannot be proven refuses and ends
    the process, so a governor never reports a started process it cannot stop.
    """
    if not argv:
        raise StopRefused("start", ifc.ARGUMENT_MISSING, "no process to start")
    kwargs.setdefault("creationflags", 0)
    kwargs["creationflags"] |= CREATE_SUSPENDED
    process = __import__("subprocess").Popen(argv, **kwargs)
    hooks_check._join_job(process)
    if not in_job(process):
        try:
            process.kill()
        except OSError:
            pass
        raise StopRefused("start", ifc.POLICY_REFUSED,
                          "the process could not be put in the kill-on-close "
                          "job; it was ended suspended and nothing ran")
    resume(process)
    return process


def in_job(process):
    """True only when Windows itself says the process is in a job."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE,
                                        ctypes.POINTER(wintypes.BOOL))
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    inside = wintypes.BOOL()
    ok = kernel32.IsProcessInJob(wintypes.HANDLE(int(process._handle)), None,
                                 ctypes.byref(inside))
    return bool(ok and inside.value)


def resume(process):
    """Resume every thread of a process started with CREATE_SUSPENDED."""
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    ntdll.NtResumeProcess.argtypes = (ctypes.c_void_p,)
    ntdll.NtResumeProcess.restype = ctypes.c_long
    status = ntdll.NtResumeProcess(ctypes.c_void_p(int(process._handle)))
    if status != 0:
        try:
            process.kill()
        except OSError:
            pass
        raise StopRefused("resume", ifc.POLICY_REFUSED,
                          f"the suspended process did not resume (status "
                          f"{status}); it was ended")
    return process


def kill_tree(process):
    """End a started process and every process in its job; True when it did."""
    if process is None:
        return False
    return bool(hooks_check._job_kill_tree(process))
