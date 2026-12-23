#!/usr/bin/env python3
"""The twin test: files mode is the reference; store mode answers the same.

Two roots, each with two state dirs, driven with `loopctl`'s own `bind` and
`job0` in the same drawn order; commands are applied two per tick (and now and
then a late tick), one store tick is made to fail once, the clock is set back,
and the files root crosses to the store after the first step. Every sequence
ends with two clean runs a second apart and then demands EQUALITY: the store may
differ earlier only by being stricter (a pending request, a stale board, the
gate's "ask again"), never by allowing what the files block.

The suite runs a fixed list; the wider sweep is by hand:

    TWIN_SEQUENCES=5000 python harnesses/kimi-code/loop/tests/test_twin.py
"""
import json
import os
import random
import shutil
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
import state_commands  # noqa: E402

SEQUENCES = int(os.environ.get("TWIN_SEQUENCES", "200"))
STEPS = int(os.environ.get("TWIN_STEPS", "6"))
SESSIONS = ("s1", "s2", "s3")
STORE_STRICTER = ("pending:", "snapshot_", "ask_again")
WIRE = HERE.parents[1] / "wirewatch" / "tests" / "fixtures" / "wire"
FIXED = (0, 1, 2, 3)
CLI_SEQUENCES = 3
LOOPCTL = HERE.parent / "loopctl.py"
HOOK = HERE.parents[1] / "hooks" / "proctor_advancement_gate.ps1"


class Clock:
    def __init__(self, at):
        self.ms = at

    def __call__(self):
        return self.ms

    def iso(self, offset=0):
        return loop_state.utc_now((self.ms + offset) / 1000.0)


class _Fail:
    once = False


def _flaky(handlers):
    mapping = handlers.mapping()

    def wrap(function):
        def call(conn, ledger, request):
            if _Fail.once:
                _Fail.once = False
                raise __import__("sqlite3").OperationalError("disk I/O error")
            return function(conn, ledger, request)
        return call
    return {name: wrap(function) for name, function in mapping.items()}


class Side:
    def __init__(self, root, dirs, clock, db=None, flaky=False):
        self.root = Path(root)
        self.dirs = {name: Path(path) for name, path in dirs.items()}
        self.clock = clock
        self.db = Path(db) if db else None
        self.flaky = flaky
        self._commands = None

    def mode(self):
        return loop_state.store_for(self.root, control_db=self.db).mode

    def bind(self, name, session, max_age):
        spec = loop_spec.LoopSpec(session_id=session,
                                  state_dir=str(self.dirs[name]),
                                  job0_max_age_ms=max_age)
        loopctl.bind(spec, state_root=self.root, control_db=self.db,
                     wait_seconds=0.0)

    def job0(self, name, wire):
        loopctl.job0(self.dirs[name], wires=[str(WIRE / wire)],
                     state_root=self.root, control_db=self.db,
                     wait_seconds=0.0)

    def commands(self):
        if self._commands is None:
            store = loop_state.store_for(self.root, control_db=self.db)
            handlers = loop_state.LoopHandlers()
            mapping = _flaky(handlers) if self.flaky else handlers.mapping()
            self._commands = state_commands.StateCommands(
                store.db, store.spool, store.state_root,
                handlers=mapping,
                snapshot_parts={"loop": handlers.snapshot_part})
        return self._commands

    def tick(self):
        if self.mode() == loop_state.MODE_CONTROL:
            self.commands().take()

    def close(self):
        if self._commands is not None:
            self._commands.close()

    def gate(self, session=None, state_dir=None):
        return loop_state.gate(root=self.root, session=session,
                               state_dir=state_dir)


def _seed(base):
    files_root, store_root = base / "files", base / "store"
    dirs = {"a": "a", "b": "b"}
    files = {name: files_root / name for name in dirs}
    store = {name: store_root / name for name in dirs}
    for path in list(files.values()) + list(store.values()):
        path.mkdir(parents=True)
    return files_root, files, store_root, store, Clock(int(time.time() * 1000))


def _family(reason):
    text = str(reason)
    for family in STORE_STRICTER:
        if text.startswith(family):
            return family
    return None


def run_sequence(seed, steps=STEPS, tmp=None):
    base = Path(tmp or tempfile.mkdtemp(prefix="twin-"))
    out = {"compared": 0, "differences": 0, "allowed": 0, "found": [],
           "allowed_found": []}
    try:
        files_root, files_dirs, store_root, store_dirs, clock = _seed(base)
        db = store_root / "control.db"
        ledger.Ledger.create(db).close()
        a = Side(files_root, files_dirs, clock)
        b = Side(store_root, store_dirs, clock, flaky=True)
        saved = {key: os.environ.get(key) for key in
                 ("BVH_PATH_STATE", "BVH_PATH_SPOOL", "MODEL_PROCTOR_LOOP_ROOT")}
        os.environ["BVH_PATH_STATE"] = str(base / "a-state")
        os.environ["BVH_PATH_SPOOL"] = str(base / "a-spool")
        os.environ.pop("MODEL_PROCTOR_LOOP_ROOT", None)
        old_now = (loopctl.now_ms, loop_state.now_ms)
        old_fsync = os.fsync
        old_ns = loop_state.time.time_ns
        loopctl.now_ms = clock
        loop_state.now_ms = clock
        loop_state.time.time_ns = lambda: clock.ms * 1_000_000
        os.fsync = lambda _fd: None
        rng = random.Random(seed)
        pending = []

        def apply(command):
            pending.append(command)
            if len(pending) >= (3 if rng.random() < 0.25 else 2):
                flush()

        def flush():
            for one in pending:
                one(a)
                one(b)
            pending.clear()
            a.tick()
            b.tick()
            compare()

        def compare(final=False):
            pairs = [(name, a.gate(session=name), b.gate(session=name))
                     for name in SESSIONS + ("nobody",)]
            for name, side in a.dirs.items():
                pairs.append(("dir-" + name, a.gate(state_dir=side),
                              b.gate(state_dir=b.dirs[name])))
            for name, cmp_a, cmp_b in pairs:
                out["compared"] += 1
                if cmp_a[0] == cmp_b[0]:
                    continue
                out["differences"] += 1
                family = _family(cmp_b[1])
                if (not final and cmp_a[0] is True and cmp_b[0] is False
                        and family in STORE_STRICTER):
                    out["allowed"] += 1
                    out["allowed_found"].append((name, cmp_a, cmp_b))
                    continue
                out["found"].append((seed, name, cmp_a, cmp_b))

        try:
            for name in a.dirs:
                a.bind(name, "s1", 600_000)
                b.bind(name, "s1", 600_000)
            loopctl.import_files(store_root, every=True, control_db=db)
            b.db = db
            b.tick()
            for position in range(steps):
                choice = rng.random()
                name = rng.choice(("a", "b"))
                if choice < 0.30:
                    session = rng.choice(SESSIONS)
                    max_age = rng.choice([600_000, 30_000])
                    apply(lambda side: side.bind(name, session, max_age))
                elif choice < 0.75:
                    wire = rng.choice(("benign_tdd.jsonl", "65f71599.jsonl"))
                    apply(lambda side: side.job0(name, wire))
                elif choice < 0.80:
                    clock.ms -= rng.choice([1000, 60_000])
                elif choice < 0.86:
                    _Fail.once = True       # one handler fails, once
                else:
                    flush()
                if position == 0:
                    # the files root crosses after the first step
                    flush()
                    loopctl.import_files(files_root, every=True)
                    a.db = loop_state.store_for(files_root).db
                    a.tick()
            flush()
            # honest recovery: two clean runs a second apart on every dir
            for round_no in range(2):
                clock.ms += 1000
                for name in a.dirs:
                    a.job0(name, "benign_tdd.jsonl")
                    b.job0(name, "benign_tdd.jsonl")
                a.tick()
                b.tick()
            compare(final=True)
            return (out["compared"], out["differences"], out["allowed"],
                    out["found"], out["allowed_found"])
        finally:
            a.close()
            b.close()
            loopctl.now_ms, loop_state.now_ms = old_now
            loop_state.time.time_ns = old_ns
            os.fsync = old_fsync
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


def _run(cmd, env, inp=None):
    return subprocess.run([str(one) for one in cmd], input=inp, text=True,
                          capture_output=True, env=env, timeout=120,
                          cwd=str(Path(tempfile.gettempdir())))


class TwinTest(unittest.TestCase):
    def test_the_fixed_list_answers_the_same_at_the_end(self):
        compared = differences = allowed = 0
        found = []
        started = time.monotonic()
        for seed in FIXED:
            out = run_sequence(seed)
            compared += out[0]
            differences += out[1]
            allowed += out[2]
            found.extend(out[3])
        print("twin fixed: %d sequences, %d comparisons, %d differences "
              "(%d allowed), %.1f s"
              % (len(FIXED), compared, differences, allowed,
                 time.monotonic() - started))
        self.assertEqual(found, [], found[:3])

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

    def test_three_sequences_through_the_real_cli_and_the_hook(self):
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
    total = [0, 0, 0]
    bad = []
    keep = bool(os.environ.get("TWIN_KEEP"))
    base = int(os.environ.get("TWIN_SEED_BASE", "0"))
    for seed in range(base, base + SEQUENCES):
        out = run_sequence(seed)
        total[0] += out[0]
        total[1] += out[1]
        total[2] += out[2]
        bad.extend(out[3])
        if seed % 100 == 99:
            print("twin progress: %d sequences, %d comparisons, %d differences"
                  % (seed + 1, total[0], total[1]), flush=True)
        if out[3] and not keep:
            break
    print("twin: %d sequences, %d comparisons, %d differences (%d allowed)"
          % (SEQUENCES, total[0], total[1], total[2]))
    for one in bad[:5]:
        print("DIFF", one)
    raise SystemExit(1 if bad else 0)
