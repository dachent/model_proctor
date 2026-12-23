#!/usr/bin/env python3
"""The twin test: files mode is the reference, store mode must answer as it does.

One sequence drives two roots with the same commands — one root in files mode,
the other already on a store — ticking after each command, and compares the one
gate for every session and every state dir. The suite runs a *fixed list picked
by coverage* (every step kind, every stop kind, the import at the start, middle
and end, every store-stricter prefix); the wider sweep is by hand:

    TWIN_SEQUENCES=5000 python harnesses/kimi-code/loop/tests/test_twin.py

The store may differ only by being stricter, and the two wide reasons are
checked exactly: a `stops_unresolved` may keep only a key the order rule (B3)
keeps, and a `job0_stale` must name the stamp the order rule keeps and the
binding's max age. Any other difference is a failure.
"""
import json
import os
import random
import re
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
import state_service  # noqa: E402

SEQUENCES = int(os.environ.get("TWIN_SEQUENCES", "200"))
STEPS = int(os.environ.get("TWIN_STEPS", "8"))
SESSIONS = ("sess-one", "sess-two", "sess-three")
STEP_KINDS = ("bind", "clean", "stop", "drift", "unknown", "nokeys",
              "clear-known", "clear-unknown", "notify", "time", "import")
STOP_KINDS = ("stop", "drift", "unknown", "nokeys")
IMPORT_POSITIONS = ("start", "middle", "end")
STORE_PREFIXES = ("pending:", "snapshot_", "bind_refused:", "store_unreadable",
                  "stops_unresolved", "job0_stale")
# the fixed list: scripted names plus a few random seeds (chosen for coverage)
FIXED = ("kinds", "import-start", "import-middle", "import-end", "pending",
         "stale", "lost", "stale-bind", 3, 11)
CLI_SEQUENCES = 3


def _family(reason):
    text = str(reason)
    for family in STORE_PREFIXES:
        if text.startswith(family):
            return family
    return None


class Clock:
    def __init__(self, at):
        self.ms = at

    def __call__(self):
        return self.ms

    def iso(self, offset=0):
        return loop_state.utc_now((self.ms + offset) / 1000.0)


def _write_escalations(state_dir, keys):
    path = Path(state_dir) / "wirewatch" / "escalations.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for key in keys:
            handle.write(json.dumps({"severity": "stop", "key": key}) + "\n")


class Side:
    """One root, driven by the real commands; `db` is set once it is a store."""

    def __init__(self, root, state_dir, clock, db=None):
        self.root = Path(root)
        self.dir = Path(state_dir)
        self.clock = clock
        self.db = Path(db) if db else None
        self._counter = 0
        self._commands = None
        # the order rule's own record: the last run's effective time and the
        # stop keys a non-clean run keeps (what the store may be stricter about)
        self.expected = {"max_age": 600_000, "stamp": None, "keys": set()}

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
        else:
            entry = loopctl._snapshot_loop(loop_state.LoopClient(self.store()),
                                           loop_state.loop_id_of(self.dir)) or {}
            document = loopctl._bind_document(spec, self.dir, None,
                                              self.clock.ms, "0" * 64, "")
            self._put("loop_bind", {
                "loop_id": loop_state.loop_id_of(self.dir),
                "installed": document,
                "expected_revision": int(entry.get("revision") or 0),
                "actor_role": "owner"})
        self.expected["max_age"] = max_age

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

    def _expected_run(self, run):
        at = self.clock.ms
        finished = run.get("finished_at")
        effective = at if isinstance(finished, bool) or not isinstance(
            finished, (int, float)) else int(min(finished, at))
        keys = [key for key in (run.get("stop_keys") or []) if key]
        clean = (run.get("verdict") == "NOMINAL") and not keys
        if clean:
            if self.expected["stamp"] is None or effective >= self.expected[
                    "stamp"]:
                self.expected["keys"] = set()
        else:
            self.expected["keys"] |= set(keys)
        self.expected["stamp"] = effective

    def job0(self, run, files_only=False):
        if not files_only and self.mode() == loop_state.MODE_CONTROL:
            self._put("loop_job0", {"loop_id": loop_state.loop_id_of(self.dir),
                                    "run": run, "actor_role": "owner"})
            self._expected_run(run)
            return
        run_path = self.dir / "job0" / "last_run.json"
        run_path.parent.mkdir(parents=True, exist_ok=True)
        loopctl.write_json(run_path, run)
        if "stop_keys" in run:
            _write_escalations(self.dir, run.get("stop_keys") or [])
        self._expected_run(run)

    def clear(self, key):
        loopctl.clear_key(self.dir, key, "twin", at=self.clock.ms,
                          state_root=self.root, control_db=self.db,
                          wait_seconds=0.0)
        self.expected["keys"].discard(key)

    def notify(self, keys):
        payload = {"session_id": "twin", "findings": [{"key": k} for k in keys],
                   "at": self.clock.ms}
        loopctl.notify(payload, state_root=self.root, state_dir=self.dir,
                       control_db=self.db, toast=lambda *a: "shown",
                       at=self.clock.ms, wait_seconds=0.0)

    def gate(self, session=None, state_dir=None):
        return loop_state.gate(root=self.root, session=session,
                               state_dir=state_dir)


def _seed(base):
    files_root = base / "files"
    store_root = base / "store"
    files_dir = files_root / "a"
    store_dir = store_root / "a"
    for path in (files_dir, store_dir):
        path.mkdir(parents=True)
    return files_root, files_dir, store_root, store_dir, Clock(
        int(time.time() * 1000))


def template_db(path):
    path = Path(path)
    if not path.exists():
        ledger.Ledger.create(path).close()
    return path


def _rational(reason, side, now):
    """The two wide reasons may be stricter only where the order rule says so."""
    text = str(reason)
    match = re.match(r"stops_unresolved:(\d+):(.*)", text)
    if match:
        count, keys = int(match.group(1)), [
            key for key in match.group(2).split(",") if key]
        expected = side.expected["keys"]
        return (count == len(expected)
                and set(keys) == set(sorted(expected)[:3]))
    match = re.match(r"job0_stale:age=(-?\d+)ms>max=(\d+)ms", text)
    if match:
        age, maximum = int(match.group(1)), int(match.group(2))
        stamp = side.expected["stamp"]
        return (stamp is not None and maximum == side.expected["max_age"]
                and age == now - stamp)
    return False


def _compare(a, b, sessions, now, meta, found, allowed_found):
    compared = differences = allowed = 0
    pairs = [(name, a.gate(session=name), b.gate(session=name))
             for name in sessions + ("nobody",)]
    pairs.append(("dir", a.gate(state_dir=a.dir), b.gate(state_dir=b.dir)))
    for name, cmp_a, cmp_b in pairs:
        compared += 1
        family = _family(cmp_b[1])
        if family:
            meta["store_prefixes"].add(family)
        if cmp_a[0] == cmp_b[0]:
            continue
        differences += 1
        if cmp_a[0] is True and cmp_b[0] is False:
            if family in ("pending:", "snapshot_", "bind_refused:",
                          "store_unreadable"):
                allowed += 1
                allowed_found.append((name, cmp_a, cmp_b))
                continue
            if family in ("stops_unresolved", "job0_stale") \
                    and _rational(cmp_b[1], b, now):
                allowed += 1
                allowed_found.append((name, cmp_a, cmp_b))
                continue
        found.append((name, cmp_a, cmp_b))
    return compared, differences, allowed


def run_sequence(seed=None, script=None, steps=STEPS, tmp=None, template=None):
    """One twin sequence (a random seed or a scripted name); returns evidence."""
    base = Path(tmp or tempfile.mkdtemp(prefix="twin-"))
    evidence = {"compared": 0, "differences": 0, "allowed": 0, "found": [],
                "allowed_found": [], "meta": {"steps": set(), "stop_kinds": set(),
                                              "imports": set(),
                                              "store_prefixes": set()}}
    try:
        files_root, files_dir, store_root, store_dir, clock = _seed(base)
        db = store_root / "control.db"
        template = template_db(template or base / "_template.db")
        if not os.environ.get("TWIN_NO_TEMPLATE"):
            shutil.copyfile(template, db)
        a = Side(files_root, files_dir, clock)
        b = Side(store_root, store_dir, clock)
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
        found = evidence["found"]
        allowed = evidence["allowed_found"]
        meta = evidence["meta"]

        def step(kind, run, no_tick=False):
            run()
            if not no_tick:
                a.tick()
                b.tick()
            meta["steps"].add(kind)
            if kind in STOP_KINDS:
                meta["stop_kinds"].add(kind)
            compared, differences, ok = _compare(a, b, SESSIONS, clock.ms, meta,
                                                 found, allowed)
            evidence["compared"] += compared
            evidence["differences"] += differences
            evidence["allowed"] += ok

        def do_bind(session, max_age):
            def run():
                a.bind(session, max_age)
                b.bind(session, max_age)
            step("bind", run)

        def do_job0(kind, offset=0, keys=()):
            run = {"finished_at": clock.ms + offset, "verdict": "NOMINAL",
                   "stops": 0, "stop_keys": []}
            if kind == "stop":
                run.update({"verdict": "ESCALATED", "stops": 1,
                            "stop_keys": list(keys or ["K1"])})
            elif kind == "drift":
                run.update({"verdict": "DRIFT", "reason": "d"})
            elif kind == "unknown":
                run.update({"verdict": "UNKNOWN", "reason": "u"})
            elif kind == "nokeys":
                run.update({"verdict": "ESCALATED", "stops": 1})
                run.pop("stop_keys")

            def go():
                a.job0(dict(run))
                b.job0(dict(run))
            step(kind, go)

        def do_clear(key, kind):
            def go():
                a.clear(key)
                b.clear(key)
            step(kind, go)

        def do_notify():
            step("notify", lambda: (a.notify(["K1"]), b.notify(["K1"])))
        def do_time(delta=660_000):
            def go():
                clock.ms += delta
            step("time", go)
        def do_import(position):
            def go():
                a_state = base / "a-state"
                a_state.mkdir(exist_ok=True)
                target = a_state / "control.db"
                if not target.exists() and not os.environ.get(
                        "TWIN_NO_TEMPLATE"):
                    shutil.copyfile(template, target)
                loopctl.import_files(files_root, every=True)
                a.db = loop_state.store_for(files_root).db
            step("import", go)
            meta["imports"].add(position)

        try:
            a.bind("sess-one", 600_000)
            b.bind("sess-one", 600_000)
            loopctl.import_files(store_root, every=True, control_db=db)
            b.db = db
            b.tick()
            if script:
                script(locals())
            else:
                rng = random.Random(seed)
                key_no = [0]
                for position in range(steps):
                    choice = rng.random()
                    if choice < 0.22:
                        do_bind(rng.choice(SESSIONS),
                                rng.choice([600_000, 30_000, 4_000]))
                    elif choice < 0.62:
                        kind = rng.choice(("clean", "stop", "drift", "unknown",
                                           "nokeys"))
                        key_no[0] += 1
                        offset = rng.choice([-20_000, 0, 5_000, 3_600_000])
                        do_job0(kind, offset,
                                ["K%d" % key_no[0]] if kind == "stop" else ())
                    elif choice < 0.74:
                        do_clear(rng.choice(["K1", "K2", "nowhere"]),
                                 "clear-known")
                    elif choice < 0.82:
                        do_notify()
                    elif choice < 0.94:
                        do_time(rng.choice([1000, 60_000, 660_000]))
                    else:
                        do_import("start" if position == 0 else
                                  "end" if position == steps - 1 else "middle")
            return (evidence["compared"], evidence["differences"],
                    evidence["allowed"], evidence["found"],
                    evidence["allowed_found"], evidence["meta"])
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


def _scripts():
    """The scripted sequences: one per coverage need, tiny and deterministic."""

    def kinds(ctx):
        ctx["do_bind"]("sess-one", 600_000)
        ctx["do_job0"]("clean")
        ctx["do_job0"]("stop", 0, ["K1"])
        # the order rule keeps K1: the clean run is older, so the store stays
        # stricter and the files answer is allowed (an exact stops_unresolved)
        ctx["do_job0"]("clean", -5_000)
        ctx["do_job0"]("drift")
        ctx["do_job0"]("unknown")
        ctx["do_job0"]("nokeys")
        ctx["do_clear"]("K1", "clear-known")
        ctx["do_clear"]("nowhere", "clear-unknown")
        ctx["do_notify"]()
        # a future stamp: the files trust it, the store clamps it, and after
        # time passes the store is exactly as stale as the order rule says
        ctx["do_job0"]("clean", 3_600_000)
        ctx["do_time"](660_000)

    def imports(position):
        def script(ctx):
            if position == "start":
                ctx["do_import"]("start")
            ctx["do_bind"]("sess-one", 600_000)
            ctx["do_job0"]("stop", 0, ["K1"])
            if position == "middle":
                ctx["do_import"]("middle")
            ctx["do_job0"]("clean", 5000)
            ctx["do_clear"]("K1", "clear-known")
            if position == "end":
                ctx["do_import"]("end")
        return script

    def pending(ctx):
        ctx["do_bind"]("sess-one", 600_000)
        run = {"finished_at": ctx["clock"].ms, "verdict": "ESCALATED",
               "stops": 1, "stop_keys": ["KP"]}
        ctx["a"].job0(dict(run))
        ctx["b"].job0(dict(run))
        ctx["meta"]["steps"].add("stop")
        ctx["meta"]["stop_kinds"].add("stop")
        compared, differences, ok = _compare(
            ctx["a"], ctx["b"], SESSIONS, ctx["clock"].ms, ctx["meta"],
            ctx["found"], ctx["allowed"])
        ctx["evidence"]["compared"] += compared
        ctx["evidence"]["differences"] += differences
        ctx["evidence"]["allowed"] += ok
        ctx["a"].tick()
        ctx["b"].tick()

    def stale(ctx):
        ctx["do_bind"]("sess-one", 600_000)
        ctx["do_job0"]("clean")
        ctx["b"].tick()
        path = state_service.snapshot_path(ctx["b"].store().state_root)
        body = json.loads(path.read_text("utf-8"))
        body["tick_at"] = "2020-01-01T00:00:00"
        path.write_text(json.dumps(body), encoding="utf-8")
        _compare(ctx["a"], ctx["b"], SESSIONS, ctx["clock"].ms, ctx["meta"],
                 ctx["found"], ctx["allowed"])
        ctx["b"].tick()

    def lost(ctx):
        ctx["do_bind"]("sess-one", 600_000)
        ctx["b"].tick()
        path = ctx["b"].db
        kept = path.read_bytes()
        path.write_bytes(b"not a database")
        try:
            _compare(ctx["a"], ctx["b"], SESSIONS, ctx["clock"].ms,
                     ctx["meta"], ctx["found"], ctx["allowed"])
        finally:
            path.write_bytes(kept)
        ctx["b"].tick()

    def stale_bind(ctx):
        ctx["do_bind"]("sess-one", 600_000)
        ctx["b"].tick()
        loop_state.LoopClient(ctx["b"].store()).submit("loop_bind", {
            "loop_id": loop_state.loop_id_of(ctx["b"].dir),
            "installed": {"session_id": "sess-two",
                          "state_dir": str(ctx["b"].dir)},
            "expected_revision": 0, "actor_role": "owner"},
            sid="another-caller", timeout=0)
        ctx["b"].tick()
        _compare(ctx["a"], ctx["b"], SESSIONS, ctx["clock"].ms, ctx["meta"],
                 ctx["found"], ctx["allowed"])

    return {"kinds": kinds, "import-start": imports("start"),
            "import-middle": imports("middle"), "import-end": imports("end"),
            "pending": pending, "stale": stale, "lost": lost,
            "stale-bind": stale_bind}


def run_fixed(template=None):
    scripts = _scripts()
    compared = differences = allowed = 0
    found = []
    meta = {"steps": set(), "stop_kinds": set(), "imports": set(),
            "store_prefixes": set()}
    for entry in FIXED:
        if isinstance(entry, str):
            out = run_sequence(script=scripts[entry], template=template)
        else:
            out = run_sequence(seed=entry, template=template)
        compared += out[0]
        differences += out[1]
        allowed += out[2]
        found.extend(out[3])
        for name in meta:
            meta[name] |= out[5][name]
    return compared, differences, allowed, found, meta


WIRE = HERE.parents[2] / "wirewatch" / "tests" / "fixtures" / "wire"
LOOPCTL = HERE.parent / "loopctl.py"
HOOK = HERE.parents[1] / "hooks" / "proctor_advancement_gate.ps1"


def _run(cmd, env, inp=None):
    return subprocess.run([str(one) for one in cmd], input=inp, text=True,
                          capture_output=True, env=env, timeout=120,
                          cwd=str(Path(tempfile.gettempdir())))


@unittest.skipIf(os.environ.get("TWIN_SKIP"), "twin skipped for timing")
class TwinTest(unittest.TestCase):
    def test_the_fixed_list_covers_every_rule_and_answers_the_same(self):
        base = Path(tempfile.mkdtemp(prefix="twin-suite-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        started = time.monotonic()
        compared, differences, allowed, found, meta = run_fixed(
            template_db(base / "template.db"))
        seconds = time.monotonic() - started
        self.assertEqual(found, [], found[:3])
        for name in ("steps", "stop_kinds", "imports", "store_prefixes"):
            self.assertTrue(meta[name], name)
        self.assertTrue(set(STEP_KINDS) <= meta["steps"],
                        set(STEP_KINDS) - meta["steps"])
        self.assertTrue(set(STOP_KINDS) <= meta["stop_kinds"],
                        set(STOP_KINDS) - meta["stop_kinds"])
        self.assertTrue(set(IMPORT_POSITIONS) <= meta["imports"],
                        set(IMPORT_POSITIONS) - meta["imports"])
        self.assertTrue(set(STORE_PREFIXES) <= meta["store_prefixes"],
                        set(STORE_PREFIXES) - meta["store_prefixes"])
        print("twin fixed: %d comparisons, %d differences (%d allowed), %.1f s"
              % (compared, differences, allowed, seconds))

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
    template = template_db(Path(tempfile.mkdtemp(prefix="twin-t-")) / "t.db")
    for seed in range(base, base + SEQUENCES):
        out = run_sequence(seed=seed, template=template)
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
