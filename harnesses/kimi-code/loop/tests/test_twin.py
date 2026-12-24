#!/usr/bin/env python3
"""The twin: files mode is the reference, and side A never leaves it.

Two roots, the same steps in the same drawn order. Side A is a loop root in
**files mode from the first step to the last** — `loopctl`'s own `bind`, `job0`
(through its own `_Recorder`), `clear` and `notify` write the files, and every
gate question about it is answered by `loopctl.files_decision`. Side B is
`control.db` mode from before the first step (an empty store with its marker):
the same calls spool requests, and `StateCommands.take()` applies them.

A step is drawn with its values bound at that moment (`_draw` returns them
frozen), never read later, and is done twice — once on each side. After every
step both gates are asked for every session and for every state dir. Between
steps control may be *stricter* than the files, and only in these ways: an
unanswered request (`pending:*`), a board nobody ticked (`snapshot_*`) and the
gate's own `ask_again`. Looser — control allowing what the files block — is
never allowed, at any step. Where the store does not know a state dir yet
because its bind is still queued, the dir question is counted as `unknown` (the
session question carries the same fact as `pending:loop_bind`).

The steps are: bind, rebind (one session onto a second dir), a second session
(one dir onto another session), `job0` with NOMINAL, ESCALATED (with stops),
LOCKED, UNKNOWN and DRIFT, `clear`, `notify`, a bind the store must refuse
(the same value through loopctl on both sides), an old loopctl copy's write
followed by an import, time forward, and a tick — or no tick, so several
commands pile up in one tick and some ticks come late.

One failure may be injected per sequence, by name, always on side B and always
through B's own code, never by editing a file it reads:

  `unreadable_file`      a request file cannot be read for one tick
  `locked_claim`         `database is locked` once, at the claim
  `locked_apply`         `database is locked` once, inside the handler
  `file_away`            the claimed request's file is away for one tick
  `late_writer`          a writer's reserve is taken, its file comes later
  `clock_back`           the clock is set back two minutes
  `restart_mid_tick`     the governor dies after applying, before the board
  `held_many`            a restore holds more than 150 facts, a bind behind
                         them, and the run that lands as `accept_restored` does

At the end the failures are over: the queue is ticked until a tick takes
nothing (at most ten), equality of answer and reason is demanded there, then
two clean runs a second apart on every bound dir, and equality again. One
difference stays, named by state and reason family and never by seed: a run
whose own stamp lies in the future — the store clamps it to the moment its
request was written and the files take the stamp as written, so the store
reads it older by exactly the lie.

The suite runs a fixed list (one sequence per failure, three without); the
wider sweep is the script's own mode, one sequence per process at a time:

    TWIN_SEQUENCES=250 TWIN_FAILURES=1 python test_twin.py 11
"""
import json
import hashlib
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
_OVERRIDE = os.environ.get("TWIN_REPO")
_REPO = Path(_OVERRIDE) if _OVERRIDE else HERE.parents[3]
for _path in (_REPO / "harnesses" / "kimi-code" / "loop", _REPO / "core",
              _REPO / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import loop_spec  # noqa: E402
import loop_state  # noqa: E402
import loopctl  # noqa: E402
import resume  # noqa: E402
import state_commands  # noqa: E402
import state_service  # noqa: E402

SESSIONS = ("s1", "s2", "s3")
DIRS = ("a", "b")
STORE_STRICTER = ("pending:", "snapshot_", "ask_again")
WIRE = HERE.parents[1] / "wirewatch" / "tests" / "fixtures" / "wire"
LOOPCTL = HERE.parent / "loopctl.py"
HOOK = HERE.parents[1] / "hooks" / "proctor_advancement_gate.ps1"

STEPS = int(os.environ.get("TWIN_STEPS", "10"))
SEQUENCES = int(os.environ.get("TWIN_SEQUENCES", "200"))
FAILURES = ("unreadable_file", "locked_claim", "locked_apply", "file_away",
            "late_writer", "clock_back", "restart_mid_tick", "held_many")
#: One sequence per failure, then three without (the suite's fixed list).
FIXED = ((1, "unreadable_file"), (2, "locked_claim"), (3, "locked_apply"),
         (4, "file_away"), (5, "late_writer"), (6, "clock_back"),
         (7, "restart_mid_tick"), (8, "held_many"),
         (9, None), (10, None), (11, None))
CLI_SEQUENCES = 1


class Clock:
    """The one clock both sides read; it starts a little ahead of real time so
    a file's own mtime is never in its future (a reserve stays live)."""

    def __init__(self, at):
        self.ms = int(at)

    def __call__(self):
        return self.ms


class Side:
    """One root, its state dirs, and the mode the marker says it is in."""

    def __init__(self, root, dirs, clock, db=None):
        self.root = Path(root)
        self.dirs = {name: Path(path) for name, path in dirs.items()}
        self.clock = clock
        self.db = Path(db) if db else None
        self._commands = None

    def mode(self):
        return loop_state.store_for(self.root, control_db=self.db).mode

    def _store(self):
        return loop_state.store_for(self.root, control_db=self.db)

    @property
    def spool_root(self):
        return self._store().spool

    # -- the loop's own commands -----------------------------------------
    def bind(self, name, session, max_age):
        spec = loop_spec.LoopSpec(session_id=session,
                                  state_dir=str(self.dirs[name]),
                                  job0_max_age_ms=max_age)
        return loopctl.bind(spec, state_root=self.root, wait_seconds=0.0)

    def record_run(self, name, run):
        """A Job 0 record through loopctl's own recorder: files or a request."""
        store = loopctl.store_for(self.dirs[name], self.root, self.db)
        recorder = loopctl._Recorder(store, self.dirs[name],
                                     wait_seconds=0.0)
        return recorder.run(dict(run), [])

    def clear(self, name, key, reason):
        return loopctl.clear_key(self.dirs[name], key, reason,
                                 at=self.clock.ms, state_root=self.root,
                                 wait_seconds=0.0)

    def notify(self, session):
        return loopctl.notify({"session_id": session}, state_root=self.root,
                              toast=lambda title, body: "dry-run",
                              at=self.clock.ms, repeat_ms=60_000,
                              dry_run=True, wait_seconds=0.0)

    # -- the governor -----------------------------------------------------
    def commands(self):
        if self._commands is None:
            store = self._store()
            handlers = loop_state.LoopHandlers()
            self._commands = state_commands.StateCommands(
                store.db, store.spool, store.state_root,
                handlers=handlers.mapping(),
                snapshot_parts={"loop": handlers.snapshot_part})
            # the twin judges what a tick does, never how often a disk syncs
            self._commands._conn.execute("PRAGMA synchronous=OFF")
        return self._commands

    def tick(self):
        if self.mode() != loop_state.MODE_CONTROL:
            return
        # a tick that could not write its board names it; the next one writes
        # the same board with nothing left to apply. Waiting for that is what an
        # operator does, and it keeps a comparison off a board the store is
        # already ahead of (A3: a sharing error on the snapshot's replace).
        for _attempt in range(3):
            answers, named = self.commands().take()
            if not any("the snapshot was not written" in str(one.get("why"))
                       for one in named):
                return

    def close(self):
        if self._commands is not None:
            self._commands.close()
            self._commands = None

    def gate(self, session=None, state_dir=None):
        return loop_state.gate(root=self.root, session=session,
                               state_dir=state_dir)

    def bound(self, name):
        return (self.dirs[name] / "installed.json").is_file()


# ---------------------------------------------------------------------------
# the steps
# ---------------------------------------------------------------------------

def _draw(rng, bound):
    """One step, every value fixed now: nothing is read when it is applied."""
    roll = rng.random()
    if not bound or roll < 0.24:
        return {"kind": "bind", "dir": rng.choice(DIRS),
                "session": rng.choice(SESSIONS),
                "max_age": rng.choice([600_000, 600_000, 30_000])}
    if roll < 0.34:
        other = [name for name in DIRS
                 if bound.get(name) and
                 any(bound.get(one) == bound[name] for one in DIRS
                     if one != name)]
        if other:
            name = rng.choice(other)
            return {"kind": "rebind", "dir": name,
                    "session": bound[name],
                    "max_age": rng.choice([600_000, 30_000])}
        name = rng.choice(DIRS)
        return {"kind": "rebind", "dir": name,
                "session": rng.choice(SESSIONS),
                "max_age": rng.choice([600_000, 30_000])}
    if roll < 0.42:
        name = rng.choice([one for one in DIRS if bound.get(one)] or list(DIRS))
        others = [one for one in SESSIONS if one != bound.get(name)]
        return {"kind": "second", "dir": name,
                "session": rng.choice(others) if others else "s2",
                "max_age": rng.choice([600_000, 30_000])}
    if roll < 0.74:
        name = rng.choice([one for one in DIRS if bound.get(one)] or list(DIRS))
        verdict = rng.choice(["NOMINAL", "ESCALATED", "ESCALATED", "LOCKED",
                              "UNKNOWN", "DRIFT"])
        keys = (list(rng.choice([["K1"], ["K1", "K2"], ["K3"]]))
                if verdict == "ESCALATED" else [])
        return {"kind": "job0", "dir": name, "verdict": verdict,
                "keys": keys,
                "offset": rng.choice([0, 0, -1_000, -30_000, 60_000])}
    if roll < 0.82:
        name = rng.choice([one for one in DIRS if bound.get(one)] or list(DIRS))
        return {"kind": "clear", "dir": name,
                "key": rng.choice(["K1", "K2", "K3"]),
                "reason": "owner reviewed"}
    if roll < 0.86:
        return {"kind": "notify", "session": rng.choice(SESSIONS)}
    if roll < 0.90:
        return {"kind": "bad_bind", "dir": rng.choice(DIRS),
                "session": rng.choice(SESSIONS)}
    if roll < 0.93:
        return {"kind": "old_write", "dir": rng.choice(DIRS),
                "session": rng.choice(SESSIONS),
                "max_age": rng.choice([600_000, 30_000]),
                "keys": list(rng.choice([["K1"], ["K1", "K2"], ["K3"]])),
                # a fair share puts the IDENTICAL earlier installed.json back
                # beside the store (C1), after whatever rebind happened since
                "identical": rng.random() < 0.5}
    if roll < 0.96:
        return {"kind": "forward", "ms": rng.choice([1_000, 60_000, 650_000])}
    return {"kind": "tick"}


def _track(step, bound):
    if step["kind"] in ("bind", "rebind", "second"):
        bound[step["dir"]] = step["session"]


def _run_record(clock, step):
    return {"finished_at": clock.ms + step["offset"],
            "verdict": step["verdict"],
            "reason": None if step["verdict"] == "NOMINAL" else "twin",
            "stops": len(step["keys"]), "stop_keys": list(step["keys"]),
            "findings": len(step["keys"]), "wires": [], "wire_bytes": 0,
            "journal": None, "summary_sha256": "d" * 64}


def _quiet(side):
    """Tick until a tick takes nothing (at most eight); True when it is empty."""
    if side.mode() != loop_state.MODE_CONTROL:
        return True
    for _attempt in range(8):
        answers, named = side.commands().take()
        if not answers and not named:
            return True
    return False


def _stored_run(side, name):
    """The store's own Job-0 record for one dir, as its board carries it."""
    try:
        snapshot = state_service.read_snapshot(side._store().state_root)
        loops = (((snapshot.payload or {}).get("parts") or {})
                 .get("loop") or {}).get("loops") or {}
        entry = loops.get(loop_state.loop_id_of(side.dirs[name])) or {}
        return entry.get("job0") or {}
    except Exception:
        return {}


def _queue_holds(side, name):
    """True when the store's queue for one dir holds anything unfinished (A1).

    A `received` row whose file is away gives a tick nothing to answer and
    nothing to name, so the queue cannot be read from a tick's output: it is
    asked the way the import asks it.
    """
    try:
        rows, _why = loop_state._store_rows(side.db)
        entries, error = loop_state._spool_entries(side.spool_root, rows)
        if error:
            return True
        loop_id = loop_state.loop_id_of(side.dirs[name])
        folder = loop_state.sid_for(loop_id)
        return any(one["kind"] != "settled"
                   and (one["sid"] == folder
                        or (one["loop_id"]
                            and loop_state._same_loop(one["loop_id"], loop_id)))
                   for one in entries)
    except Exception:
        return True


def _old_run(step, stamp):
    """The run record an old loopctl copy writes: its verdict and its stops."""
    return {"finished_at": stamp, "verdict": "ESCALATED", "reason": "twin",
            "stops": len(step["keys"]), "stop_keys": list(step["keys"]),
            "findings": len(step["keys"]), "wires": [], "wire_bytes": 0}


def _old_document(side, step, clock, stored=None):
    """The installed.json bytes an old loopctl copy writes for one dir."""
    if stored is not None:
        return stored
    state_dir = side.dirs[step["dir"]]
    spec = loop_spec.LoopSpec(session_id=step["session"],
                              state_dir=str(state_dir),
                              job0_max_age_ms=step["max_age"])
    prompt = loop_spec.render_prompt(spec)
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    return json.dumps(loopctl._bind_document(spec, state_dir, None, clock.ms,
                                             prompt, digest))


def _write_files(side, step, document, run):
    """installed.json and last_run.json, as the old tool writes them."""
    directory = side.dirs[step["dir"]]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "installed.json").write_text(document, encoding="utf-8")
    (directory / "job0").mkdir(parents=True, exist_ok=True)
    (directory / "job0" / "last_run.json").write_text(json.dumps(run),
                                                      encoding="utf-8")


def _old_write(a, b, step, clock, old_bytes=None):
    """The old tool's write, B's import of it, and then the same on A (B1).

    B's files go down first and its crossing is asked; only when the import
    takes them is A written with its own document, so a refusal (A1's busy
    queue, or an answer B cannot take over, C1 rule 3) leaves A untouched and
    is counted, never skipped silently. `future` says whether the stamp written
    lies after the drawn clock, which is what the clamp excuses (A2).
    """
    old_bytes = old_bytes if old_bytes is not None else {}
    key_of = lambda side: (str(side.root), step["dir"])  # noqa: E731
    _quiet(b)
    clock.ms += 1_000
    stored = _stored_run(b, step["dir"]).get("finished_at")
    stamp = clock.ms
    if isinstance(stored, int) and not isinstance(stored, bool) \
            and stored >= stamp:
        stamp = stored + 1_000            # a clock set back still writes later
    run = _old_run(step, stamp)
    directory = b.dirs[step["dir"]]
    same = old_bytes.get(key_of(b)) if step.get("identical") else None
    document = _old_document(b, step, clock, same)
    _write_files(b, step, document, run)
    if b.mode() == loop_state.MODE_CONTROL:
        try:
            loopctl.import_files(state_root=str(b.root),
                                 state_dirs=[str(directory)])
        except SystemExit as exc:
            assert "import_refused" in str(exc), exc
            for name in (Path("installed.json"), Path("job0") / "last_run.json"):
                path = directory / name
                if path.is_file():
                    path.unlink()
            return {"refused_old_write": True}
    old_bytes[key_of(b)] = document
    same_a = old_bytes.get(key_of(a)) if step.get("identical") else None
    document_a = _old_document(a, step, clock, same_a)
    _write_files(a, step, document_a, run)
    old_bytes[key_of(a)] = document_a
    b.tick()
    return {"future": stamp > clock.ms}


def _apply(step, a, b, clock, old_bytes=None):
    """The same step on both sides; a tick is B's alone (A has none)."""
    kind = step["kind"]
    if kind in ("bind", "rebind", "second"):
        for side in (a, b):
            side.bind(step["dir"], step["session"], step["max_age"])
    elif kind == "bad_bind":
        # B2's value: both sides must refuse it before anything is written
        for side in (a, b):
            try:
                side.bind(step["dir"], step["session"], 500_000.5)
            except SystemExit:
                pass
    elif kind == "old_write":
        return _old_write(a, b, step, clock, old_bytes)
    elif kind == "job0":
        run = _run_record(clock, step)
        for side in (a, b):
            side.record_run(step["dir"], run)
    elif kind == "clear":
        for side in (a, b):
            side.clear(step["dir"], step["key"], step["reason"])
    elif kind == "notify":
        for side in (a, b):
            side.notify(step["session"])
    elif kind == "forward":
        clock.ms += step["ms"]
    elif kind == "tick":
        b.tick()
    return {}


# ---------------------------------------------------------------------------
# the injected failures: one per sequence, always on side B
# ---------------------------------------------------------------------------

class Failure:
    name = "none"
    kinds = None          # the step kinds this failure may be attached to

    def __init__(self, a, b, clock, variant=False):
        self.a, self.b, self.clock = a, b, clock
        self.variant = bool(variant)
        self.done = False

    def pre(self, step=None):
        pass

    def post(self, step=None):
        self.done = True


class BindFailure(Failure):
    """A failure on one bind, made sharp.

    A stop run for the bind's dir is written **before** the failing tick, so a
    store that skips the bind applies the newer run first and can never let the
    bind win afterwards (B1). With `variant` the same session is also bound to
    the other dir before that tick, so a store that lost the bind answers for
    that session from a clean dir alone (B2). Files mode holds the new binding,
    the stop, and — with `variant` — both dirs.
    """
    kinds = ("rebind", "second")

    def __init__(self, a, b, clock, variant=False):
        super().__init__(a, b, clock, variant)
        self.variant = variant
        self.target = None
        self._state = None
        self._restore = None

    def pre(self, step=None):
        self.drain(step)
        real = state_service.write_request
        state = {"id": None}

        def capture(spool, request, *args, **kwargs):
            state["id"] = request.request_id
            return real(spool, request, *args, **kwargs)

        state_service.write_request = capture
        self._state = state
        self._restore = lambda: setattr(state_service, "write_request", real)

    def drain(self, step):
        """The injected bind must be the front of its folder: finish what is
        there before it (a few ticks; nothing is stuck before the failure)."""
        name = (step or {}).get("dir")
        if name is None:
            return
        folder = self.b.spool_root / loop_state.sid_for(
            loop_state.loop_id_of(self.b.dirs[name]))
        conn = self.b.commands()._conn
        for _attempt in range(6):
            waiting = list(folder.glob("req-*.json")) if folder.is_dir() else []
            rows = conn.execute(
                "SELECT count(*) FROM spool_requests WHERE state='received' "
                "AND sid=?", (folder.name,)).fetchone()[0]
            if not waiting and not rows:
                return
            self.b.tick()

    def target_id(self):
        self._restore()
        self.target = self._state["id"]
        assert self.target is not None, "the bind wrote no request"
        return self.target

    def post(self, step=None):
        target = self.target_id()
        name, session = step.get("dir"), step.get("session")
        assert name is not None and session is not None, "a bind names both"
        run = {"finished_at": self.clock.ms, "verdict": "ESCALATED",
               "reason": "twin", "stops": 1, "stop_keys": ["HK"],
               "findings": 1, "wires": [], "wire_bytes": 0}
        other = next((one for one in DIRS if one != name), None)
        for side in (self.a, self.b):
            side.record_run(name, run)
            if self.variant and other:
                side.bind(other, session, 600_000)
        self.fail_tick(target)      # the bind is skipped, the run lands
        self.b.tick()               # the bind retries here
        self.b.tick()
        self.done = True

    def fail_tick(self, target):
        raise NotImplementedError


class UnreadableFile(BindFailure):
    """The bind's file cannot be read for one tick."""
    name = "unreadable_file"

    def fail_tick(self, target):
        spool = str(self.b.spool_root)
        fired = {"done": False}
        real = Path.read_bytes

        def broken(path):
            if (not fired["done"] and path.name == "req-%s.json" % target
                    and str(path).startswith(spool)):
                fired["done"] = True
                raise PermissionError("held open by another process")
            return real(path)

        Path.read_bytes = broken
        try:
            self.b.tick()
        finally:
            Path.read_bytes = real
        assert fired["done"], "the bind's file was not read in that tick"


class LockedClaim(BindFailure):
    """`database is locked` once, at the claim of that one bind."""
    name = "locked_claim"

    def fail_tick(self, target):
        real = state_commands.StateCommands._claim
        state = {"once": True}

        def flaky(commands, request, digest):
            if state["once"] and request.request_id == target:
                state["once"] = False
                raise sqlite3.OperationalError("database is locked")
            return real(commands, request, digest)

        state_commands.StateCommands._claim = flaky
        try:
            self.b.tick()
        finally:
            state_commands.StateCommands._claim = real
        assert not state["once"], "the bind was not claimed in that tick"


class LockedApply(BindFailure):
    """`database is locked` once, inside the handler of that one bind."""
    name = "locked_apply"

    def fail_tick(self, target):
        commands = self.b.commands()
        saved = dict(commands._handlers)
        state = {"once": True}

        def wrap(function):
            def call(conn, ledger_, request):
                if state["once"] and request.request_id == target:
                    state["once"] = False
                    raise sqlite3.OperationalError("database is locked")
                return function(conn, ledger_, request)
            return call

        commands._handlers.update({verb: wrap(function)
                                   for verb, function in saved.items()})
        try:
            self.b.tick()
        finally:
            commands._handlers.clear()
            commands._handlers.update(saved)
        assert not state["once"], "the bind's handler did not run"

class FileAway(Failure):
    staged = True
    """The claimed request's file is away for one tick, then back."""
    name = "file_away"

    def __init__(self, a, b, clock, variant=False):
        super().__init__(a, b, clock, variant)
        self.path = None
        self.hold = None
        self.stage = 0

    def post(self, step=None):
        if self.stage == 0:
            commands = self.b.commands()
            real = commands._record_handler
            state = {"armed": True}

            def wrapper(request, revision, digest):
                if state["armed"] and request.verb in loop_state.HANDLER_VERBS:
                    state["armed"] = False
                    path = (self.b.spool_root / request.sid /
                            ("req-%s.json" % request.request_id))
                    if path.is_file():
                        self.path = path
                        self.hold = path.with_name(path.name + ".away")
                        path.rename(self.hold)
                    raise sqlite3.OperationalError("disk I/O error")
                return real(request, revision, digest)

            commands._record_handler = wrapper
            try:
                self.b.tick()
            finally:
                del commands._record_handler
            assert self.path is not None, "no request was claimed"
            self.stage = 1
            return
        self.hold.rename(self.path)
        self.b.tick()
        self.done = True


class LateWriter(Failure):
    staged = True
    """A writer takes its reserve, and writes its file a step later."""
    name = "late_writer"
    #: a bind that has not been written yet is invisible to any gate: the
    #: files applied it and the store cannot know it exists. So the late
    #: request is one for a loop the store already knows.
    kinds = ("job0", "clear")

    def __init__(self, a, b, clock, variant=False):
        super().__init__(a, b, clock, variant)
        self.captured = None
        self.reserve = None
        self.stage = 0
        self._restore = None

    def pre(self, step=None):
        if self.stage:
            return
        real = state_service.write_request
        state = {"captured": None}

        def capture(spool, request, *args, **kwargs):
            state["captured"] = (Path(spool), request)
            return state_service.request_path(spool, request.sid,
                                              request.request_id)

        state_service.write_request = capture
        self._state = state
        self._restore = lambda: setattr(state_service, "write_request", real)

    def post(self, step=None):
        if self.stage == 0:
            self._restore()
            captured = self._state["captured"]
            assert captured is not None, "no request was written in that step"
            self.captured = captured
            spool, request = captured
            number = int(str(request.request_id).split("-")[0])
            # the reserve lives in the writer's own folder, where a queue has
            # to stop at it (Q2/Q3)
            self.reserve = (Path(spool) / request.sid /
                            (".reserve-%d" % number))
            self.reserve.parent.mkdir(parents=True, exist_ok=True)
            self.reserve.write_text("", encoding="utf-8")
            self.b.tick()               # the reserve stops the folder
            self.stage = 1
            return
        spool, request = self.captured
        state_service.write_request(spool, request)
        self.reserve.unlink(missing_ok=True)
        self.b.tick()
        self.done = True


class ClockBack(Failure):
    """The clock is set back two minutes; both sides read the same one."""
    name = "clock_back"

    def pre(self, step=None):
        self.clock.ms -= 120_000
        self.done = True


class RestartMidTick(Failure):
    """The governor dies after applying, before the board: a restart tick."""
    name = "restart_mid_tick"

    def post(self, step=None):
        commands = self.b.commands()
        real = commands.publish

        def killed():
            raise RuntimeError("killed before the board")

        commands.publish = killed
        try:
            self.b.tick()
        finally:
            commands.publish = real
        self.b.close()                 # the process is gone
        self.b.tick()                  # a fresh one: the board, then answers
        self.done = True


class HeldMany(Failure):
    """More than 150 facts held by a restore, a bind behind them, and the run
    that lands as `accept_restored` does."""
    name = "held_many"

    def __init__(self, a, b, clock, variant=False):
        super().__init__(a, b, clock, variant)
        self.dir = None
        self.session = None
        self.max_age = 0
        self.key = "HK"

    def pre(self, step=None):
        real = resume.restore_state
        unaccepted = {"state": "unaccepted", "drill": "twin-drill",
                      "restored_at": "", "restored_seq": 0}
        resume.restore_state = lambda conn: dict(unaccepted)
        try:
            name = self.dir or ("a" if self.a.bound("a") else "b")
            self.dir = name
            loop_id = loop_state.loop_id_of(self.b.dirs[name])
            for index in range(151):
                result = loop_state.LoopClient(
                    self.b._store(), wait_seconds=0.0).submit(
                        "loop_notify",
                        {"loop_id": loop_id,
                         "findings": [], "at": 1,
                         "repeat_ms": 0, "actor_role": "owner"},
                        sid="a%03d" % index)
                assert result["state"] == "pending", result
            # the bind, behind them, on both sides at once
            for side in (self.a, self.b):
                side.bind(name, self.session, self.max_age)
            self.b.tick()              # every folder's front: all held
            resume.restore_state = lambda conn: {"state": "none"}
            # the run that lands as the act is recorded: fresh, and newer
            run = {"finished_at": self.clock.ms, "verdict": "ESCALATED",
                   "reason": "twin", "stops": 1, "stop_keys": [self.key],
                   "findings": 1, "wires": [], "wire_bytes": 0}
            for side in (self.a, self.b):
                side.record_run(name, run)
            self.b.tick()              # old: 150 held, then this fresh run
            self.b.tick()              # old: the held bind, superseded
            # the writers' folders are swept once their requests are settled:
            # 151 folders on every later gate question would only cost time
            unsettled = self.b.commands()._conn.execute(
                "SELECT COUNT(*) FROM spool_requests WHERE "
                "state='received'").fetchone()[0]
            if not unsettled:
                for index in range(151):
                    shutil.rmtree(self.b.spool_root / ("a%03d" % index),
                                  ignore_errors=True)
        finally:
            resume.restore_state = real
        self.done = True


FAILURE_CLASSES = {one.name: one for one in
                   (UnreadableFile, LockedClaim, LockedApply, FileAway,
                    LateWriter, ClockBack, RestartMidTick, HeldMany)}


# ---------------------------------------------------------------------------
# one sequence
# ---------------------------------------------------------------------------

def _family(reason):
    text = str(reason)
    for family in STORE_STRICTER:
        if text.startswith(family):
            return family
    return None


def _clamped_to_the_write(kind, name, left, right, future, bound, side):
    """The one named exception: a run whose stamp lies in the future.

    The store clamps a `finished_at` later than the request's own write time and
    the files take the stamp as written, so the store reads that run older —
    stale where the files are fresh, or stale by a larger age where both are —
    by exactly the lie. It is asked here by reason family and state, never by
    seed, and only while such a run is the last one written for the dir.
    """
    if kind == "dir":
        touched = name in future
    elif kind == "session":
        touched = any(one in future for one, session in bound.items()
                      if _same(session, name))
        if not touched:
            touched = any(one in future for one in _board_dirs(side, name))
    else:
        touched = False
    if not touched:
        return False
    # the store may only be STRICTER here: it blocks where the files do not,
    # and it says so with stale's own words — an open store is never excused
    return not right[0] and str(right[1]).startswith("job0_stale")


def _board_dirs(side, session):
    """The dir names the store's own board binds to this session."""
    try:
        snapshot = state_service.read_snapshot(side._store().state_root)
        loops = (((snapshot.payload or {}).get("parts") or {})
                 .get("loop") or {}).get("loops") or {}
        out = set()
        for entry in loops.values():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("session_id") or "").casefold() != \
                    str(session).casefold():
                continue
            out.add(Path(str(entry.get("state_dir") or
                           entry.get("loop_id") or "")).name)
        return out
    except Exception:
        return set()


def _same(bound_session, asked):
    return str(bound_session).casefold() == str(asked).casefold()


def _seed(base):
    files_root, store_root = base / "files", base / "store"
    files = {name: files_root / name for name in DIRS}
    store = {name: store_root / name for name in DIRS}
    for path in list(files.values()) + list(store.values()):
        path.mkdir(parents=True)
    clock = Clock(int(time.time() * 1000))
    return files_root, files, store_root, store, clock


def run_sequence(seed, failure=None, steps=None, tmp=None):
    """One drawn sequence on both sides; the result says what was compared."""
    base = Path(tmp or tempfile.mkdtemp(prefix="twin-"))
    steps = STEPS if steps is None else steps
    out = {"seed": seed, "failure": failure, "compared": 0,
           "files_questions": 0, "not_files": [], "differences": 0,
           "allowed": 0, "unknown": 0, "clamped": 0, "refused_old_write": 0,
           "found": [],
           "allowed_found": [], "clamped_found": [],
           "log": []}
    #: dirs whose last written run claims a finish later than its write
    future = set()
    #: the installed.json bytes the old tool wrote last, per dir (C1's identical
    #: draw puts them back unchanged)
    old_bytes = {}
    try:
        files_root, files_dirs, store_root, store_dirs, clock = _seed(base)
        db = base / "state" / "control.db"
        db.parent.mkdir()
        ledger.Ledger.create(db).close()
        a = Side(files_root, files_dirs, clock)
        b = Side(store_root, store_dirs, clock, db=db)
        # B starts in control.db mode before the first step: an empty store,
        # and the marker that says so
        loop_state.write_marker(store_root, db, "twin-0")

        saved = {key: os.environ.get(key) for key in
                 ("BVH_PATH_STATE", "BVH_PATH_SPOOL",
                  "MODEL_PROCTOR_LOOP_ROOT", "MODEL_PROCTOR_CONTROL_DB")}
        os.environ["BVH_PATH_STATE"] = str(db.parent)
        os.environ["BVH_PATH_SPOOL"] = str(base / "spool")
        os.environ.pop("MODEL_PROCTOR_LOOP_ROOT", None)
        os.environ.pop("MODEL_PROCTOR_CONTROL_DB", None)
        old = (loopctl.now_ms, loop_state.now_ms, time.time_ns, os.fsync,
               loop_state.utc_now)
        loopctl.now_ms = clock
        loop_state.now_ms = clock
        # the *decisions* read the drawn clock; the store's own stamps, the
        # snapshot's age and a reserve's liveness stay on the machine's clock,
        # which is what makes a clock set back an age effect and not a board
        # that reads as the future. A writer's own `requested_at` is the drawn
        # clock too: that time belongs to the record, and a clamp may use it
        def _utc(at=None):
            if at is not None:
                return str(at)
            return time.strftime("%Y-%m-%dT%H:%M:%S",
                                 time.gmtime(clock.ms / 1000.0))
        loop_state.utc_now = _utc
        time.time_ns = lambda: clock.ms * 1_000_000
        os.fsync = lambda _fd: None

        def compare(final=False, phase="step"):
            questions = [("session", s) for s in SESSIONS]
            questions.append(("session", "nobody"))
            questions += [("dir", name) for name in DIRS]
            # one mode reading per compare, not per question (it is a listing)
            left_mode = a.mode()
            for kind, name in questions:
                if kind == "session":
                    left = a.gate(session=name)
                    right = b.gate(session=name)
                else:
                    left = a.gate(state_dir=a.dirs[name])
                    right = b.gate(state_dir=b.dirs[name])
                out["compared"] += 1
                if left_mode == loop_state.MODE_FILES:
                    out["files_questions"] += 1
                else:
                    out["not_files"].append((seed, kind, name))
                item = (seed, kind, name, left, right, len(out["log"]), phase)
                if left[0] == right[0] and left[1] == right[1]:
                    continue
                if (_clamped_to_the_write(kind, name, left, right, future,
                                          bound, b)):
                    # the one named exception: a run whose own stamp lies in
                    # the future. The store clamps it to the moment it was
                    # written and the files take it as written, so the store
                    # reads it older than the files do — by the lie, no more.
                    out["clamped"] += 1
                    out["clamped_found"].append(item)
                    continue
                if final:
                    # the end demands equality of answer AND reason, after the
                    # queue is empty and again after the clean runs; the one
                    # exception is a dir the files never bound, which the store
                    # may only answer as unknown
                    if (left[0] == right[0] and kind == "dir"
                            and not a.bound(name) and not right[0]):
                        out["unknown"] += 1
                        continue
                    out["differences"] += 1
                    out["found"].append(item)
                    continue
                if left[0] == right[0]:
                    continue
                if (left[0] is True and right[0] is False
                        and _family(right[1]) in STORE_STRICTER):
                    out["allowed"] += 1
                    out["allowed_found"].append(item)
                    continue
                if (kind == "dir" and left[0] is True and right[0] is False
                        and str(right[1]).startswith("loop_unknown")
                        and a.bound(name)):
                    # the bind is still in the store's queue: the session
                    # question carries the same fact as pending:loop_bind
                    out["unknown"] += 1
                    continue
                if (_clamped_to_the_write(kind, name, left, right, future,
                                          bound, b)):
                    # the one named exception: a run whose own stamp lies in
                    # the future. The store clamps it to the moment it was
                    # written and the files take it as written, so the store
                    # reads it older than the files do — by the lie, no more.
                    out["clamped"] += 1
                    out["clamped_found"].append(item)
                    continue
                out["differences"] += 1
                out["found"].append(item)

        try:
            rng = random.Random(seed)
            bound = {}
            plan = []
            for _ in range(steps):
                step = _draw(rng, bound)
                _track(step, bound)
                plan.append(step)
            # the failure goes on a step that writes something of a kind it can
            # use (one per sequence), so its tick has a queue in front of it
            writes = [index for index, step in enumerate(plan)
                      if step["kind"] in ("bind", "rebind", "second", "job0",
                                          "clear", "notify")]
            kinds = getattr(FAILURE_CLASSES.get(failure), "kinds", None)
            if kinds is not None:
                writes = [index for index in writes
                          if plan[index]["kind"] in kinds]
                if not writes and failure:
                    # nothing of the right kind was drawn: add one now, drawn
                    # from what the plan has already bound
                    name = next(one for one in DIRS if bound.get(one))
                    if failure == "late_writer":
                        step = {"kind": "job0", "dir": name,
                                "verdict": "NOMINAL", "keys": [], "offset": 0}
                    else:
                        session = next(one for one in SESSIONS
                                       if one != bound[name])
                        step = {"kind": "rebind", "dir": name,
                                "session": session, "max_age": 600_000}
                        bound[name] = session
                    _track(step, bound)
                    plan.append(step)
                    writes = [len(plan) - 1]
            at = rng.choice(writes) if writes else len(plan) - 1
            if (failure and at == len(plan) - 1
                    and getattr(FAILURE_CLASSES[failure], "staged", False)):
                # a staged failure finishes on the step after its own
                plan.append({"kind": "forward", "ms": 1_000})

            active = None
            for index, step in enumerate(plan):
                if failure and index == at:
                    active = FAILURE_CLASSES[failure](
                        a, b, clock, variant=rng.random() < 0.5)
                    if isinstance(active, HeldMany):
                        active.dir = step.get("dir") if bound.get(
                            step.get("dir")) else next(
                                (one for one in DIRS if bound.get(one)), "a")
                        current = bound.get(active.dir, "s1")
                        active.session = next(one for one in SESSIONS
                                              if one != current)
                        active.max_age = 600_000
                if active is not None:
                    active.pre(step)
                result = _apply(step, a, b, clock, old_bytes) or {}
                if step["kind"] == "job0":
                    if step["offset"] > 0:
                        future.add(step["dir"])
                    else:
                        future.discard(step["dir"])
                if step["kind"] == "old_write":
                    # only a stamp written after the drawn clock is a lie the
                    # clamp can excuse (A2)
                    if result.get("future"):
                        future.add(step["dir"])
                    else:
                        future.discard(step["dir"])
                    if result.get("refused_old_write"):
                        out["refused_old_write"] += 1
                if active is not None:
                    active.post(step)
                out["log"].append(str(step))
                compare()
                if active is not None and active.done:
                    active = None
            # the failures are over: tick until a tick takes nothing (at most
            # ten), then demand equality with the queue empty — the clean runs
            # below must not be what hides a leftover difference
            for _attempt in range(10):
                answers, named = b.commands().take()
                if not answers and not named:
                    break
            compare(final=True, phase="quiet")
            for _round in range(2):
                clock.ms += 1_000
                for name in DIRS:
                    if not a.bound(name):
                        continue
                    run = {"finished_at": clock.ms, "verdict": "NOMINAL",
                           "reason": None, "stops": 0, "stop_keys": [],
                           "findings": 0, "wires": [], "wire_bytes": 0}
                    for side in (a, b):
                        side.record_run(name, run)
                    future.discard(name)
                b.tick()
            compare(final=True, phase="clean")
            return out
        finally:
            a.close()
            b.close()
            loopctl.now_ms, loop_state.now_ms, time.time_ns, os.fsync, \
                loop_state.utc_now = old
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    finally:
        if os.environ.get("TWIN_KEEP_TMP"):
            print("kept", base)
        else:
            shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# the suite
# ---------------------------------------------------------------------------

def _run(cmd, env, inp=None):
    return subprocess.run([str(one) for one in cmd], input=inp, text=True,
                          capture_output=True, env=env, timeout=120,
                          cwd=str(Path(tempfile.gettempdir())))


class TwinTest(unittest.TestCase):
    def test_the_fixed_list_answers_the_same_at_the_end(self):
        compared = files = allowed = unknown = differences = 0
        clamped = busy = 0
        found = []
        started = time.monotonic()
        for seed, failure in FIXED:
            out = run_sequence(seed, failure)
            compared += out["compared"]
            files += out["files_questions"]
            allowed += out["allowed"]
            unknown += out["unknown"]
            clamped += out["clamped"]
            busy += out["refused_old_write"]
            differences += out["differences"]
            found.extend(out["found"])
            self.assertEqual(out["not_files"], [],
                             "a gate question left files mode")
            self.assertEqual(differences, 0, out["found"][:3])
        print("twin fixed: %d sequences, %d comparisons (%d in files mode), "
              "%d differences (%d allowed, %d unknown, %d clamped), "
              "%d old writes refused (busy queue or an answer B cannot take over), %.1f s"
              % (len(FIXED), compared, files, differences, allowed, unknown,
                 clamped, busy, time.monotonic() - started))
        self.assertEqual(found, [], found[:3])
        self.assertEqual(files, compared)

    def _cli_one(self, base, seed, mode):
        wire = "benign_tdd.jsonl" if seed % 2 else "65f71599.jsonl"
        tmp = base / ("s%d-%s" % (seed, mode))
        root = tmp / "loop"
        state_dir = root / "a"
        state_dir.mkdir(parents=True)
        ws = tmp / "ws"
        ws.mkdir()
        env = dict(os.environ)
        env.update({"BVH_PATH_STATE": str(tmp / "state"),
                    "BVH_PATH_SPOOL": str(tmp / "spool"),
                    "MODEL_PROCTOR_LOOP_ROOT": str(root),
                    "MODEL_PROCTOR_PYTHON": sys.executable,
                    "MODEL_PROCTOR_LOOPCTL": str(LOOPCTL)})
        for name in ("KIMI_HOOKS_OFF", "MODEL_PROCTOR_ADVANCEMENT_GATE",
                     "MODEL_PROCTOR_CONTROL_DB"):
            env.pop(name, None)
        spec = tmp / "spec.json"
        spec.write_text(json.dumps({"session_id": "cli-sess",
                                    "state_dir": str(state_dir),
                                    "job0_max_age_ms": 600000}))
        _run([sys.executable, LOOPCTL, "bind", "--spec", spec,
              "--workspace", ws], env)
        if mode == "store":
            _run([sys.executable, LOOPCTL, "import", "--all"], env)
            _run([sys.executable, LOOPCTL, "tick"], env)
        _run([sys.executable, LOOPCTL, "job0", "--state-dir", state_dir,
              "--wire", WIRE / wire, "--json"], env)
        if mode == "store":
            _run([sys.executable, LOOPCTL, "tick"], env)
        adv = _run([sys.executable, LOOPCTL, "advancement", "--state-dir",
                    state_dir], env)
        allowed = json.loads(adv.stdout)["allowed"]
        hook = _run(["pwsh", "-NoProfile", "-NonInteractive", "-File", HOOK],
                    env, inp=json.dumps({"tool_name": "Agent",
                                         "session_id": "cli-sess"}))
        return (allowed, hook.returncode)

    def test_sequences_through_the_real_cli_and_the_hook(self):
        if shutil.which("pwsh") is None:
            self.skipTest("pwsh is not on PATH")
        from concurrent.futures import ThreadPoolExecutor
        base = Path(tempfile.mkdtemp(prefix="cla-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        answers = {}
        tasks = [(seed, mode) for seed in range(CLI_SEQUENCES)
                 for mode in ("files", "store")]
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = {(seed, mode): pool.submit(self._cli_one, base, seed,
                                                 mode)
                       for seed, mode in tasks}
            for key, future in futures.items():
                answers.setdefault(key[0], {})[key[1]] = future.result()
        for seed in range(CLI_SEQUENCES):
            self.assertEqual(answers[seed]["files"], answers[seed]["store"],
                             (seed, answers[seed]))


if __name__ == "__main__":
    base_seed = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    draw_failures = bool(os.environ.get("TWIN_FAILURES"))
    total = {"compared": 0, "files": 0, "differences": 0, "allowed": 0,
             "unknown": 0, "busy": 0}
    bad = []
    for offset in range(SEQUENCES):
        seed = base_seed + offset
        failure = None
        if draw_failures:
            failure = random.Random(seed + 7919).choice(FAILURES + (None,))
        out = run_sequence(seed, failure)
        total["compared"] += out["compared"]
        total["files"] += out["files_questions"]
        total["differences"] += out["differences"]
        total["allowed"] += out["allowed"]
        total["unknown"] += out["unknown"]
        total["busy"] += out["refused_old_write"]
        bad.extend(out["found"])
        if out["not_files"]:
            bad.append(("not files", out["not_files"][:1]))
        if seed % 25 == 24:
            print("twin progress: %d sequences, %d comparisons, %d "
                  "differences" % (offset + 1, total["compared"],
                                   total["differences"]), flush=True)
        if out["found"]:
            print("FOUND seed=%s failure=%s" % (seed, failure))
            for item in out["found"][:3]:
                print("  ", item)
            for line in out["log"]:
                print("   step", line)
            break
    print("twin: %d sequences, %d comparisons (%d in files mode), %d "
          "differences (%d allowed, %d unknown), %d old writes refused (busy "
          "queue or an answer B cannot take over)"
          % (SEQUENCES, total["compared"], total["files"],
             total["differences"], total["allowed"], total["unknown"],
             total["busy"]))
    raise SystemExit(1 if bad else 0)
