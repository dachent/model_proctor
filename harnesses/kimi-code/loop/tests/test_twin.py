#!/usr/bin/env python3
"""The twin test: files mode is the reference, store mode must answer as it does.

One sequence drives two roots with the same commands — one root in files mode,
the other already on a store — ticking after each command, and compares the one
gate for every session and every state dir. Steps are drawn at random from the
loop's real verbs; fixed seeds make a failure reproducible. Where the two may
differ on purpose the store may only be *stricter* (an unanswered request, a
board nobody ticked): those are counted and listed in docs/steps/S2-P12.md.

Run the suite (200 sequences of 8 steps) with the suite; run the 5,000 once by
hand:

    TWIN_SEQUENCES=5000 python harnesses/kimi-code/loop/tests/test_twin.py
"""
import json
import os
import random
import shutil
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
import state_service  # noqa: E402

SEQUENCES = int(os.environ.get("TWIN_SEQUENCES", "200"))
STEPS = int(os.environ.get("TWIN_STEPS", "8"))
SESSIONS = ("sess-one", "sess-two", "sess-three")
# the store may be stricter on purpose, and each case is listed in
# docs/steps/S2-P12.md: an unanswered request, a board nobody ticked, and a stop
# B3 keeps one run too long
STORE_STRICTER = ("pending:", "snapshot_", "bind_refused:", "store_unreadable",
                  "stops_unresolved", "job0_stale")


class Clock:
    def __init__(self, at):
        self.ms = at

    def __call__(self):
        return self.ms

    def iso(self, offset=0):
        return loop_state.utc_now((self.ms + offset) / 1000.0)


class Side:
    """One root, driven by the real commands; `db` is set once it is a store."""

    def __init__(self, root, state_dir, clock, db=None):
        self.root = Path(root)
        self.dir = Path(state_dir)
        self.clock = clock
        self.db = Path(db) if db else None
        self._counter = 0
        self._commands = None

    def mode(self):
        return loop_state.store_for(self.root, control_db=self.db).mode

    def store(self):
        return loop_state.store_for(self.root, control_db=self.db)

    def commands(self):
        if self._commands is None:
            store = self.store()
            handlers = loop_state.LoopHandlers()
            self._commands = state_commands.StateCommands(
                store.db, store.spool, store.state_root,
                handlers=handlers.mapping(),
                snapshot_parts={"loop": handlers.snapshot_part})
        return self._commands

    def close(self):
        if self._commands is not None:
            self._commands.close()

    def bind(self, session, max_age):
        spec = loop_spec.LoopSpec(session_id=session,
                                  state_dir=str(self.dir),
                                  job0_max_age_ms=max_age)
        if self.mode() != loop_state.MODE_CONTROL:
            document = loopctl._bind_document(spec, self.dir, None,
                                              self.clock.ms, "0" * 64, "")
            loopctl.write_json(loopctl.installed_path(self.dir), document)
            return
        entry = loopctl._snapshot_loop(loopctl._loop_state().LoopClient(
            self.store()), loop_state.loop_id_of(self.dir)) or {}
        document = loopctl._bind_document(spec, self.dir, None, self.clock.ms,
                                          "0" * 64, "")
        self._put("loop_bind", {"loop_id": loop_state.loop_id_of(self.dir),
                                "installed": document,
                                "expected_revision": int(entry.get("revision")
                                                         or 0),
                                "actor_role": "owner"})

    def _put(self, verb, payload):
        self._counter += 1
        store = self.store()
        at = self.clock.ms
        rid = "%020d-%06d" % (at * 1_000_000, self._counter)
        state_service.write_request(store.spool, ifc.StateRequest(
            request_id=rid, sid="twin", verb=verb, register_revision=0,
            payload=payload, requested_at=self.clock.iso(1)))

    def tick(self):
        if self.mode() == loop_state.MODE_CONTROL:
            self.commands().take()
            return True
        return False

    def job0(self, run):
        if self.mode() == loop_state.MODE_CONTROL:
            self._put("loop_job0", {"loop_id": loop_state.loop_id_of(self.dir),
                                    "run": run, "actor_role": "owner"})
            return
        run_path = self.dir / "job0" / "last_run.json"
        run_path.parent.mkdir(parents=True, exist_ok=True)
        loopctl.write_json(run_path, run)
        if "stop_keys" in run:
            _write_escalations(self.dir, run.get("stop_keys") or [])

    def clear(self, key):
        return loopctl.clear_key(self.dir, key, "twin", at=self.clock.ms,
                                 state_root=self.root, control_db=self.db,
                                 wait_seconds=0.0)

    def notify(self, keys):
        payload = {"session_id": "twin", "findings": [{"key": k} for k in keys],
                   "at": self.clock.ms}
        loopctl.notify(payload, state_root=self.root, state_dir=self.dir,
                       control_db=self.db, toast=lambda *a: "shown",
                       at=self.clock.ms, wait_seconds=0.0)

    def gate(self, session=None, state_dir=None):
        return loop_state.gate(root=self.root, session=session,
                               state_dir=state_dir)


def _write_escalations(state_dir, keys):
    """What a real job0 writes beside last_run.json (the files fallback)."""
    path = Path(state_dir) / "wirewatch" / "escalations.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for key in keys:
            handle.write(json.dumps({"severity": "stop", "key": key}) + "\n")


def _seed(tmp):
    files_root = tmp / "files"
    store_root = tmp / "store"
    files_dir = files_root / "a"
    store_dir = store_root / "a"
    for path in (files_dir, store_dir):
        path.mkdir(parents=True)
    clock = Clock(int(time.time() * 1000))
    return files_root, files_dir, store_root, store_dir, clock


def run_sequence(seed, steps=STEPS, tmp=None):
    """One twin sequence; returns (compared, differences, allowed_diffs)."""
    base = Path(tmp or tempfile.mkdtemp(prefix="twin-"))
    try:
        files_root, files_dir, store_root, store_dir, clock = _seed(base)
        db = store_root / "control.db"
        a = Side(files_root, files_dir, clock)
        b = Side(store_root, store_dir, clock)
        b.db = None
        saved = {name: os.environ.get(name) for name in
                 ("BVH_PATH_STATE", "BVH_PATH_SPOOL", "MODEL_PROCTOR_LOOP_ROOT")}
        os.environ["BVH_PATH_STATE"] = str(base / "a-state")
        os.environ["BVH_PATH_SPOOL"] = str(base / "a-spool")
        os.environ.pop("MODEL_PROCTOR_LOOP_ROOT", None)
        old_now = (loopctl.now_ms, loop_state.now_ms)
        old_fsync = os.fsync          # durability, not the decision: skip the
        loopctl.now_ms = clock        # disk flush so thousands of sequences fit
        loop_state.now_ms = clock
        os.fsync = lambda _fd: None
        try:
            # both start bound and clean; B crosses to the store
            a.bind("sess-one", 600_000)
            b.bind("sess-one", 600_000)
            loopctl.import_files(store_root, every=True, control_db=db)
            b.db = db
            b.tick()
            rng = random.Random(seed)
            compared = differences = allowed = 0
            found = []
            allowed_found = []
            key_no = 0
            for step in range(steps):
                choice = rng.random()
                no_tick = False
                if choice < 0.22:
                    session = rng.choice(SESSIONS)
                    max_age = rng.choice([600_000, 30_000, 4_000])
                    a.bind(session, max_age)
                    b.bind(session, max_age)
                elif choice < 0.62:
                    kind = rng.choice(("clean", "stop", "drift", "unknown",
                                       "nokeys"))
                    key_no += 1
                    run = {"finished_at": clock.ms + rng.choice(
                        [-20_000, 0, 5_000, 3_600_000]),
                        "verdict": "NOMINAL", "stops": 0, "stop_keys": []}
                    if kind == "stop":
                        run.update({"verdict": "ESCALATED", "stops": 1,
                                    "stop_keys": ["K%d" % key_no]})
                    elif kind == "drift":
                        run.update({"verdict": "DRIFT", "reason": "d"})
                    elif kind == "unknown":
                        run.update({"verdict": "UNKNOWN", "reason": "u"})
                    elif kind == "nokeys":
                        run.update({"verdict": "ESCALATED", "stops": 1})
                        run.pop("stop_keys")
                    a.job0(dict(run))
                    b.job0(dict(run))
                elif choice < 0.74:
                    key = rng.choice(["K1", "K2", "nowhere"])
                    a.clear(key)
                    b.clear(key)
                elif choice < 0.82:
                    a.notify(["K1", "K2"])
                    b.notify(["K1", "K2"])
                elif choice < 0.94:
                    clock.ms += rng.choice([1000, 60_000, 660_000])
                    no_tick = True       # time passed, no command to apply
                else:
                    # the files root itself crosses; both are stores after this
                    loopctl.import_files(files_root, every=True)
                    a.db = loop_state.store_for(files_root).db
                if not no_tick:
                    a.tick()
                    b.tick()
                no_tick = False
                for name in SESSIONS + ("nobody",):
                    cmp_a = a.gate(session=name)
                    cmp_b = b.gate(session=name)
                    compared += 1
                    if cmp_a[0] != cmp_b[0]:
                        differences += 1
                        if (cmp_a[0] is True and cmp_b[0] is False
                                and str(cmp_b[1]).startswith(STORE_STRICTER)):
                            allowed += 1
                            allowed_found.append((seed, step, name,
                                                  cmp_a, cmp_b))
                        else:
                            found.append((seed, step, name, cmp_a, cmp_b))
                cmp_a = a.gate(state_dir=a.dir)
                cmp_b = b.gate(state_dir=b.dir)
                compared += 1
                if cmp_a[0] != cmp_b[0]:
                    differences += 1
                    if (cmp_a[0] is True and cmp_b[0] is False
                            and str(cmp_b[1]).startswith(STORE_STRICTER)):
                        allowed += 1
                        allowed_found.append((seed, step, "dir", cmp_a, cmp_b))
                    else:
                        found.append((seed, step, "dir", cmp_a, cmp_b))
            return compared, differences, allowed, found, allowed_found
        finally:
            a.close()
            b.close()
            loopctl.now_ms, loop_state.now_ms = old_now
            os.fsync = old_fsync
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
    finally:
        if os.environ.get("TWIN_KEEP_TMP"):
            print("kept", base)
        else:
            shutil.rmtree(base, ignore_errors=True)


WIRE = HERE.parents[2] / "wirewatch" / "tests" / "fixtures" / "wire"
LOOPCTL = HERE.parent / "loopctl.py"
HOOK = HERE.parents[1] / "hooks" / "proctor_advancement_gate.ps1"


def _run(cmd, env, inp=None):
    import subprocess
    return subprocess.run([str(one) for one in cmd], input=inp, text=True,
                          capture_output=True, env=env, timeout=120,
                          cwd=str(Path(tempfile.gettempdir())))


class CliTwin(unittest.TestCase):
    """Ten sequences through the real CLI and the hook, one files one store."""

    def test_ten_sequences_through_the_cli_and_the_hook(self):
        import shutil as _shutil
        if _shutil.which("pwsh") is None:
            self.skipTest("pwsh is not on PATH")
        base = Path(tempfile.mkdtemp(prefix="cla-"))
        self.addCleanup(_shutil.rmtree, base, ignore_errors=True)
        answers = {}
        for seed in range(10):
            wire = "benign_tdd.jsonl" if seed % 2 else "65f71599.jsonl"
            for mode in ("files", "store"):
                tmp = base / ("s%d-%s" % (seed, mode))
                root = tmp / "loop"
                state_dir = root / "a"
                state_dir.mkdir(parents=True)
                ws = tmp / "ws"
                ws.mkdir()
                env = dict(os.environ)
                env.update({
                    "BVH_PATH_STATE": str(tmp / "state"),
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
                _run([sys.executable, LOOPCTL, "job0", "--state-dir",
                      state_dir, "--wire", WIRE / wire, "--json"], env)
                if mode == "store":
                    _run([sys.executable, LOOPCTL, "tick"], env)
                adv = _run([sys.executable, LOOPCTL, "advancement",
                            "--state-dir", state_dir], env)
                allowed = json.loads(adv.stdout)["allowed"]
                hook = _run(["pwsh", "-NoProfile", "-NonInteractive", "-File",
                             HOOK], env, inp=json.dumps(
                                 {"tool_name": "Agent",
                                  "session_id": "cli-sess"}))
                answers.setdefault(seed, {})[mode] = (allowed, hook.returncode)
            self.assertEqual(answers[seed]["files"][0],
                             answers[seed]["store"][0], answers[seed])
            self.assertEqual(answers[seed]["files"][1],
                             answers[seed]["store"][1], answers[seed])


class TwinTest(unittest.TestCase):
    def test_two_hundred_sequences_of_eight_steps(self):
        compared = differences = allowed = 0
        bad = []
        for seed in range(SEQUENCES):
            result = run_sequence(seed)
            compared += result[0]
            differences += result[1]
            allowed += result[2]
            bad.extend(result[3])
            if result[3]:
                break
        self.assertEqual(bad, [], bad[:3])
        print("twin: %d sequences, %d comparisons, %d differences "
              "(%d store-stricter allowed)"
              % (SEQUENCES, compared, differences, allowed))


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
