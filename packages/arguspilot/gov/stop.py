#!/usr/bin/env python3
"""gov.stop — abort each queued prompt, then cancel children first, then read back.

GOV-4 has one shape, one order, and one answer to "quiet":

1. **Observe before the cancel.** For every session of the tree: whether the read
   succeeded, the turn it names, the queued prompts, and the processes the store
   recorded. A stop with no observation is an idle host read as quiet.
2. **Abort each queued prompt by id.** The host's cancel starts the next queued
   prompt as a new turn (S3's finding 1), so a queue that outlives the cancel is
   work that outlives the stop. An abort refused for any reason but `40402`
   (the prompt is already gone) is a standing problem: whether the queued work
   was dropped is unknown, so that answer never counts as quiet.
3. **Cancel every session of the tree, children first**, `include_background`.
4. **Read back.** Quiet means **every session was read successfully and is idle**
   (a failed read is never quiet) **and nothing is left of any started tree** —
   the job the start put it in, and the recorded tree by pid and creation time.
   A 404 counts as stopped only when a read confirms the session is gone.

**The three steps** (`STEPS`) a pass may take: `abort`, `cancel`, and `tree`.
`tree` asks the host for no verb: it is the read-back of 4, with the recorded
tree ended — a root by pid and creation time, its own descendants with it — the
last step of a stop that goes on (`gov/upkeep.py`'s one step per tick), so a stop
whose queue and turn are gone still proves the processes are. A recorded root is
ended on **every** pass, `tree` included: the third step is the read-back, not a
phase in which termination begins.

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
import os
import subprocess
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
#: The steps one pass of a stop may take, in the order a stop takes them. `tree`
#: is no verb: it asks the host for nothing and ends only the tree the store
#: recorded (pid with its creation time), then reads back — GOV-4's third step,
#: which `gov/upkeep.py` takes one per tick. One list, so the caller that names
#: the steps and the callee that refuses an unknown one cannot drift apart.
STEPS = ("abort", "cancel", "tree")
#: The activity words the host's own contract enumerates (the session view's
#: `activity` enum, `packages/arguspilot/host_api_table.json`): a page names one
#: of these and nothing else, so the list is here with the read that sees them.
ACTIVITY_WORDS = frozenset(("idle", "turn", "background"))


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


#: The access a held handle needs: enough to keep the process object — and so
#: its pid — allocated, and nothing more.
SYNCHRONIZE = 0x00100000


def hold(pid):
    """A handle on the process, held by the caller until `release`.

    Windows does not hand a pid out again while any handle to that process
    object is open, so the identity read under this handle stays the process the
    kill is aimed at: the creation-time check and the termination are one
    window. `None` where it cannot be opened — the process is already gone.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    return kernel32.OpenProcess(SYNCHRONIZE, False, int(pid)) or None


def release(handle):
    """Close the handle `hold` opened (`None` is nothing to close)."""
    if not handle:
        return
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(wintypes.HANDLE(int(handle)))


def end(identity, *, creation_time=None, running=None):
    """End one recorded process and its recorded tree; True when it is gone.

    Only a process whose pid **and** creation time are the recorded ones is
    killed: a reused number is another process, and `target()` refuses a bare
    pid for the same reason. The handle is taken **before** the identity is read
    and closed only after the kill has returned, so the number cannot be handed
    to another process between the check and the termination.

    **No handle, no kill.** An acquisition that fails is not a licence to hand
    the number to `taskkill`: nothing is ended, and the answer is `True` only
    when the store's own rule proves the process gone (`_running` is `False`);
    otherwise it is `None` — not ended. A creation time that cannot be read now
    is not "gone" either: `None`, never `True`.

    The kill takes the process's **whole tree** (`taskkill /T`): the descendants
    are the recorded root's own, and that is the tree the store recorded — a child
    is not a process anybody recorded one by one, and the plan's stop of a tree
    ends it whole. The answer is read back, so a kill that did not land is never
    reported as one; a process already gone is `True`.
    """
    if not isinstance(identity, ifc.ProcessIdentity):
        return None
    if not identity.readable:
        return None
    read_created = creation_time or ifc.process_creation_time
    read_running = running or lease_store._running
    held = hold(identity.pid)
    try:
        if held is None:
            # nothing may be ended without the handle that pins the pid; only
            # "no such process" (the store's own rule) is absence
            return True if read_running(identity.pid) is False else None
        seen = read_created(identity.pid)
        if seen is None:
            return None                   # unreadable is not gone
        if seen != identity.created_at:
            return True                   # another process: ours is gone
        if read_running(identity.pid) is False:
            return True
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID",
                                str(identity.pid)],
                               capture_output=True, text=True, timeout=60)
            else:
                os.kill(identity.pid, 9)
        except (OSError, subprocess.SubprocessError):
            return None
        return True if read_running(identity.pid) is False else None
    finally:
        release(held)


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


def _descendants(pid, table):
    """Every process under `pid`, from the store's own table (Toolhelp)."""
    if not table:
        return []
    children = {}
    for child, parent in table.items():
        children.setdefault(parent, []).append(child)
    out, stack = [], [pid]
    seen = {pid}
    while stack:
        for child in children.get(stack.pop(), ()):
            if child in seen:
                continue
            seen.add(child)
            out.append(child)
            stack.append(child)
    return out


def follow_roots(observed, table):
    """The processes to watch: the recorded ROOTS and their descendants once.

    Found on the first pass and kept, so a helper that dies between two passes
    does not take the knowledge of its children with it.
    """
    watched = {}
    for root in observed or ():
        for one in _recorded([root], root.get("sid") if isinstance(root, dict)
                             else None):
            if one.pid in watched:
                continue
            watched[one.pid] = one
            for child in _descendants(one.pid, table):
                # its creation time is read now: a later pass must still know
                # this process when its parents are gone and the number is reused
                watched.setdefault(child, ifc.ProcessIdentity(
                    child, ifc.process_creation_time(child)))
    return watched


class Reads:
    """One tick's host answers: a session is asked once, however many ask it.

    The owed episodes of a tick name the same sessions, so one answer serves
    them all (`gov/upkeep.py`'s cause read-back asks this, not the host). A
    failure is kept and raised again, so the second caller reads the failure the
    first read — never a second attempt that could answer differently.
    """

    def __init__(self, host):
        self.host = host
        self._seen = {}

    def session(self, sid):
        return self._ask("session", sid)

    def prompts(self, sid):
        return self._ask("prompts", sid)

    def _ask(self, kind, sid):
        key = (kind, sid)
        if key not in self._seen:
            try:
                self._seen[key] = (True, getattr(self.host, kind)(sid))
            except Exception as exc:          # noqa: BLE001 - kept, re-raised
                self._seen[key] = (False, exc)
        ok, value = self._seen[key]
        if not ok:
            raise value
        return value


def _read_failed(exc):
    """A failed read: the ledger's sentence, and the code beside it."""
    return ("failed", f"{type(exc).__name__}: {exc}",
            getattr(exc, "code", None) or type(exc).__name__)


def _read_state(host, sid):
    """One session's state as the host's own answer says it.

    A failed read answers its **code** beside the text: the text is the ledger's
    (`describe`), and a page may carry only the code (`gov/upkeep.py`). Only the
    **session** read may say the session is gone: a queue the host does not have
    for a session it has just answered is a failed read, never an absent
    session.
    """
    try:
        record = host.session(sid)
    except Exception as exc:
        if getattr(exc, "code", None) == ifc.KEY_LOOKUP_MISSING:
            return ("gone",)
        return _read_failed(exc)
    try:
        queue = host.prompts(sid)
    except Exception as exc:
        return _read_failed(exc)
    return ("ok", record.activity, bool(getattr(queue, "active", None)),
            tuple(getattr(queue, "queued", ()) or ()))


def _session_facts(sid, first):
    """One session's survivors as data: what it is doing, and its queue."""
    common = {"kind": "session", "sid": sid, "activity": first[1],
              "active": bool(first[2]), "queued": len(first[3]),
              "prompt_ids": list(first[3])}
    out = []
    if first[1] != "idle":
        out.append(dict(common, why="activity"))
    if first[2]:
        out.append(dict(common, why="active"))
    if first[3]:
        out.append(dict(common, why="queued"))
    return out


def read_tree(host, settled, watched, verdicts, table, passes=2,
              creation_time=None, running=None):
    """Everything of the tree that still stands, as facts; `[]` means quiet (H4).

    One function over: the session's activity and its **active and queued
    prompts**, read after the last cancel and twice, the same answer both times;
    every recorded process and every descendant found from the recorded roots by
    creation time; and the job's verdicts. `None`, an unreadable table, a
    creation time that cannot be read, a kill that answers `None`, and a 404
    that is not the host's typed envelope are all **not quiet**, and each is
    named. Only the host's typed envelope says a session is gone, and a gone
    session's processes are still looked at.

    The facts are data, not a sentence: a page is built from them and may carry
    only the code, the id, the activity, the count and the pid (`gov/upkeep.py`),
    while the ledger keeps `describe`'s sentence, exception text included.
    """
    facts = []
    for sid in settled:
        values = [_read_state(host, sid) for _ in range(passes)]
        first = values[0]
        if any(one != first for one in values[1:]):
            facts.append({"kind": "disagree", "sid": sid})
            continue
        if first[0] == "failed":
            facts.append({"kind": "read", "sid": sid, "detail": first[1],
                          "code": first[2]})
        elif first[0] == "ok":
            facts.extend(_session_facts(sid, first))
    if table is None:
        facts.append({"kind": "table"})
        table = {}
    read_running = running or lease_store._running
    read_created = creation_time or ifc.process_creation_time
    for pid, identity in sorted((watched or {}).items()):
        now_made = read_created(pid)
        if identity.created_at is None or now_made is None:
            # K1: a process whose creation time cannot be read now is not dead;
            # it is not known, and only the pid proven gone is quiet
            if read_running(pid) is not False:
                facts.append({"kind": "unreadable", "pid": pid})
            continue
        if alive(identity, creation_time, running):
            facts.append({"kind": "process", "pid": pid})
        for child in _descendants(pid, table):
            if (running or lease_store._running)(child) is not False:
                facts.append({"kind": "descendant", "pid": child, "root": pid})
    if verdicts is not None:
        given = verdicts if isinstance(verdicts, (list, tuple)) else [verdicts]
        if not given or any(one is not True for one in given):
            facts.append({"kind": "job"})
    return facts


def describe(one):
    """One survivor as the sentence the ledger keeps.

    This is the only place the text of a failed read or a refused abort is
    written down: the ledger keeps it, and a page does not (`gov/upkeep.py`).
    """
    kind = (one or {}).get("kind")
    if kind == "disagree":
        return f"{one['sid']}: its two reads disagree"
    if kind == "read":
        return (f"{one['sid']}: its read failed "
                f"({one.get('detail') or one.get('code')})")
    if kind == "session":
        if one.get("why") == "queued":
            return f"{one['sid']}: {one.get('queued')} queued"
        if one.get("why") == "active":
            return f"{one['sid']}: a prompt is active"
        return f"{one['sid']}: activity {one.get('activity')!r}"
    if kind == "table":
        return "the process table could not be read"
    if kind == "unreadable":
        return f"{one['pid']}: running and its creation time cannot be read"
    if kind == "process":
        return f"{one['pid']}: still running"
    if kind == "descendant":
        return f"{one['pid']}: a descendant of {one.get('root')} is alive"
    if kind == "job":
        return "a job kill was not confirmed"
    if kind == "abort":
        return (f"{one['sid']}: the abort of {one.get('prompt_id')} was refused "
                f"({one.get('why') or one.get('code')})")
    return f"an unreadable survivor ({kind})"


def lives(host, settled, watched, verdicts, table, passes=2, creation_time=None,
          running=None):
    """Everything of the tree that still lives, named; `[]` means quiet (H4)."""
    return [describe(one) for one in
            read_tree(host, settled, watched, verdicts, table, passes,
                      creation_time, running)]


def _readback(host, sid):
    """One session's state as the report's `readback` carries it.

    Each shape names its own keys: a readable session carries the activity, the
    active prompt and the queue; a failed read carries the sentence the ledger
    keeps and its **code under `code`** — never where a readable session's
    active prompt goes, or a truthiness check would read an error as work.
    """
    state = _read_state(host, sid)
    if state[0] == "ok":
        return {"read": "ok", "activity": state[1], "active": state[2],
                "queued": list(state[3])}
    if state[0] == "failed":
        return {"read": "failed", "activity": state[1], "code": state[2]}
    return {"read": state[0]}


def stop(host, sessions, *, observed=(), kill_started=None, wait=None,
         wait_seconds=2.0, deadline_s=30.0, creation_time=None, running=None,
         steps=("abort", "cancel"), naming=False):
    """Stop the tree by looping to a wanted state, not by a list of verbs.

    Each pass asks every session of the tree — children first — to drop its
    queue (`abort` per id) and cancel; **any answer or fault is noted and the
    next session follows**. Then `lives()` is read (after the last cancel, twice
    for the states, the recorded roots and their descendants, and the job's
    verdicts), and a pass that leaves work standing is repeated until the
    deadline. Quiet is `lives()` answering `[]`.

    `steps` is a subset of `STEPS`: `abort` and `cancel` are the verbs, and
    `tree` is the read-back alone — the tree the store recorded is ended (a
    recorded root by pid **and** creation time, with its descendants, which is
    the recorded tree; never a process outside it) and every survivor is named.
    A recorded root is ended on **every** pass, `tree` included: the third step
    is the read-back, not a phase in which termination starts.

    `naming` is the episode's **first** pass: the turn each session is running
    is read before the abort and the cancel and carried out as `named`, so the
    turn a stop ends is the one it found, never one a later hand interrupts
    (GOV-4).
    """
    steps = tuple(steps or ())
    unknown = sorted(set(steps) - set(STEPS))
    if unknown:
        raise StopRefused("stop", ifc.REQUEST_INVALID,
                          f"{unknown} is not a step of a stop")
    settled = order(sessions)
    if not settled:
        raise StopRefused("stop", ifc.ARGUMENT_MISSING,
                          "a stop names the tree it stops")
    named = _named_work(host, settled) if naming else None
    notes, aborted, refused = [], [], {}
    before = {}
    for sid in settled:
        state = _read_state(host, sid)
        before[sid] = {"read": state[0],
                       "activity": state[1] if len(state) > 1 else None,
                       "queued": list(state[3]) if len(state) > 3 else None,
                       "processes": [one.as_dict() for one in
                                     _recorded(observed, sid) if alive(one,
                                                                       creation_time,
                                                                       running)]}
    table = lease_store._process_table()
    watched = follow_roots(observed, table)
    verdicts = None
    problems = []
    started = time.monotonic()
    while True:
        for sid in settled:
            try:
                queue = host.prompts(sid)
            except Exception as exc:
                notes.append({"sid": sid, "step": "prompts",
                              "why": f"{type(exc).__name__}: {exc}"})
                queue = None
            queued = (list(getattr(queue, "queued", ()) or ())
                      if "abort" in steps else [])
            for prompt_id in queued:
                key = (sid, prompt_id)
                try:
                    result = host.abort(sid, prompt_id)
                    aborted.append({"sid": sid, "prompt_id": prompt_id,
                                    "state": _outcome_state(result),
                                    "code": getattr(result, "code", None),
                                    "host_code": getattr(result, "host_code",
                                                         None)})
                    if _outcome_state(result) == "done" or _abort_gone(result):
                        refused.pop(key, None)
                    else:
                        # the ledger keeps the host's sentence; a page carries
                        # the code alone, and the host's own number when it has
                        # one (`gov/upkeep.py`)
                        refused[key] = {
                            "why": getattr(result, "detail", None)
                            or _outcome_state(result),
                            "code": getattr(result, "code", None),
                            "host_code": getattr(result, "host_code", None)}
                except Exception as exc:
                    notes.append({"sid": sid, "step": "abort",
                                  "prompt_id": prompt_id,
                                  "why": f"{type(exc).__name__}: {exc}"})
                    if _abort_gone(exc):
                        refused.pop(key, None)
                    else:
                        refused[key] = {
                            "why": f"{type(exc).__name__}: {exc}",
                            "code": (getattr(exc, "code", None)
                                     or type(exc).__name__),
                            "host_code": getattr(exc, "host_code", None)}
            if "cancel" in steps:
                try:
                    result = host.cancel(sid)
                    if _outcome_state(result) != "done" and not _is_idle_answer(
                            result):
                        notes.append({"sid": sid, "step": "cancel",
                                      "why": getattr(result, "detail", "")})
                except Exception as exc:
                    notes.append({"sid": sid, "step": "cancel",
                                  "why": f"{type(exc).__name__}: {exc}"})
        if kill_started is not None and verdicts is None:
            try:
                verdicts = kill_started()
            except Exception as exc:
                verdicts = [None]
                notes.append({"step": "job",
                              "why": f"{type(exc).__name__}: {exc}"})
            if verdicts is None:
                # K2: a job was given and its answer is missing: not quiet
                verdicts = [None]
        if wait is not None:
            wait(wait_seconds)
        else:
            time.sleep(wait_seconds)
        table = lease_store._process_table()
        facts = read_tree(host, settled, watched, verdicts, table,
                          creation_time=creation_time, running=running)
        problems = [describe(one) for one in facts]
        for (sid, prompt_id), one in sorted(refused.items()):
            fact = dict(one, kind="abort", sid=sid, prompt_id=prompt_id)
            facts.append(fact)
            problems.append(describe(fact))
        if not problems:
            break
        if time.monotonic() - started >= deadline_s:
            break
    readback = {sid: one for sid, one in
                ((sid, _readback(host, sid)) for sid in settled)}
    report = {"settled": settled, "before": before, "aborted": aborted,
              "abort_refusals": [dict(one, sid=sid, prompt_id=prompt_id)
                                 for (sid, prompt_id), one in
                                 sorted(refused.items())],
              "survivors": facts,
              "watched": [one.as_dict() for one in watched.values()
                          if one.readable],
              "notes": notes, "readback": readback, "failures": problems,
              "killed": verdicts, "quiet": not problems}
    if named is not None:
        report["named"] = named
    if not report["quiet"]:
        refusal = StopRefused("readback", ifc.POLICY_REFUSED,
                              f"the stop is not quiet: {report_kept(report)}")
        # the caller's answer says what was proven stopped and what was not:
        # a refusal that drops the report leaves only the sentence
        refusal.report = report
        raise refusal
    return report


def _named_work(host, settled):
    """The turn each session was running when the first pass began (GOV-4).

    Read **before** the abort and the cancel: the turn a stop ends is the one it
    found, and a turn a later hand interrupts — the owner in the host's window,
    a restart — is no stop's. A session's running turn is the host's own answer
    (`turns`, the last one not ended); the prompt it was given is the identity
    the turn's own record carries (`items[].prompt_ids`), so a host that lists
    no running turn yet still names it by its prompt. An unreadable answer names
    nothing and says so: nothing is guessed.
    """
    out = []
    for sid in settled:
        one = {"sid": sid, "turn": None, "prompt": None}
        try:
            turns = [row for row in (host.turns(sid) or ())
                     if isinstance(row, dict)]
        except Exception as exc:               # noqa: BLE001 - unnamed, said
            one["why"] = f"its turns cannot be read ({type(exc).__name__})"
            turns = []
        running = [row for row in turns
                   if str(row.get("status") or "").lower() == "running"]
        if running:
            one["turn"] = str(running[-1].get("turn_id") or "") or None
        try:
            queue = host.prompts(sid)
        except Exception as exc:               # noqa: BLE001 - unnamed, said
            one["why"] = f"its queue cannot be read ({type(exc).__name__})"
            queue = None
        active = getattr(queue, "active", None)
        if isinstance(active, dict) and active.get("prompt_id"):
            one["prompt"] = str(active["prompt_id"])
        if one["turn"] or one["prompt"] or one.get("why"):
            # a session running nothing has no work to name: the row names what
            # the stop took, and an unreadable answer is named as one
            out.append(one)
    return out


def _abort_gone(result):
    """40402 is the prompt already gone; any other refusal is not quiet.

    An abort that was refused for any reason but "no such prompt" leaves it
    unknown whether the queued work was dropped, so the stop must not read
    quiet on that answer alone.
    """
    return (getattr(result, "host_code", None) == 40402
            or getattr(result, "code", None) == ifc.KEY_LOOKUP_MISSING)


def _is_idle_answer(result):
    """`cancelled:false` from an idle session is a fine answer (S3 line 24)."""
    data = getattr(result, "data", None)
    return _outcome_state(result) == "not_done" and isinstance(data, dict) \
        and data.get("cancelled") is False


def report_kept(report):
    """What is still standing, so a page says it and not "not quiet"."""
    parts = []
    for what in report.get("failures") or ():
        if isinstance(what, str):
            parts.append(what)
        else:
            parts.append(f"{what.get('sid') or ''} {what.get('step') or ''}: "
                         f"{what.get('why')}".strip())
    for what in report.get("notes") or ():
        if isinstance(what, dict) and not what.get("sid"):
            parts.append(f"note: {what.get('why')}")
    return "; ".join(part for part in parts if part) or "no observation"


# -- the process the governor started ---------------------------------------
def start(argv, **kwargs):
    """Start a process **suspended**, join it to the kill-on-close job, verify
    it is in that job, and only then let it run."""
    if not argv:
        raise StopRefused("start", ifc.ARGUMENT_MISSING, "no process to start")
    import subprocess
    kwargs.setdefault("creationflags", 0)
    kwargs["creationflags"] |= CREATE_SUSPENDED
    process = subprocess.Popen(argv, **kwargs)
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


def in_job(process, job=None):
    """True only when Windows says the process is in **that** job."""
    import ctypes
    from ctypes import wintypes
    handle = job if job is not None else getattr(process, "_bvh_job", None)
    if not handle:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE,
                                        ctypes.POINTER(wintypes.BOOL))
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    inside = wintypes.BOOL()
    ok = kernel32.IsProcessInJob(wintypes.HANDLE(int(process._handle)),
                                 wintypes.HANDLE(int(handle)),
                                 ctypes.byref(inside))
    return bool(ok and inside.value)


def resume(process):
    """Resume every thread of a process started with CREATE_SUSPENDED."""
    import ctypes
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
