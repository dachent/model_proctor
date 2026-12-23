#!/usr/bin/env python3
"""The loop on the one store, driven through the real tools (P12).

What this suite pins:

  * the acceptance item `led-1-loop-state-moved-to-control`: a real `loopctl
    bind`, `import`, `verify`, `job0`, `clear` and `advancement` leave rows and
    ledger events in the governor's store, and the board is its one snapshot —
    no `installed.json`, `delivered.jsonl` or `job0/last_run.json` is written or
    read after the crossing;
  * the mode is written down in `<loop root>/store.json`, the root comes from
    `paths.py` (with `MODEL_PROCTOR_LOOP_ROOT` still winning), and a write
    outside it is refused by `paths.resolve`;
  * the host gate: a bound loop with a stale, missing or unreadable snapshot
    blocks the spawn (exit 2) — the case S1a carried — while a session the store
    does not name is inert, and the gate does not grow by 200 ms;
  * the crossing: the real files are imported once, every field survives, the
    old names are renamed, a busy root refuses by name, and the two modes answer
    the same about advancement.

Every store is created under a temporary directory.

Run: python -m unittest discover -s harnesses/kimi-code/loop/tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOP = HERE.parent
ROOT = HERE.parents[3]
WIRE_DIR = ROOT / "harnesses" / "kimi-code" / "wirewatch" / "tests" / "fixtures" / "wire"
HOOK = ROOT / "harnesses" / "kimi-code" / "hooks" / "proctor_advancement_gate.ps1"
LOOPCTL = LOOP / "loopctl.py"
PWSH = shutil.which("pwsh")

for _path in (LOOP, ROOT / "core", ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import ledger  # noqa: E402
import loop_spec  # noqa: E402
import loop_state  # noqa: E402
import loopctl  # noqa: E402
import state_service  # noqa: E402

WAIT = 0.05
ENV_KEYS = ("BVH_PATH_STATE", "BVH_PATH_SPOOL", "BVH_PATH_LOOP_STATE",
            "MODEL_PROCTOR_LOOP_ROOT", "MODEL_PROCTOR_CONTROL_DB")


def spec_for(state_dir, session="session-store"):
    return loop_spec.LoopSpec(session_id=session, state_dir=str(state_dir))


class _Case(unittest.TestCase):
    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
        self._tmp = tempfile.TemporaryDirectory(prefix="loop-store-")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "loop"
        self.root.mkdir()
        self.workspace = self.tmp / "ws"
        self.workspace.mkdir()
        self.state = self.tmp / "state"
        self.state.mkdir()
        os.environ["BVH_PATH_STATE"] = str(self.state)
        os.environ["BVH_PATH_SPOOL"] = str(self.tmp / "spool")
        os.environ["MODEL_PROCTOR_LOOP_ROOT"] = str(self.root)
        os.environ.pop("MODEL_PROCTOR_CONTROL_DB", None)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.spec = spec_for(self.state_dir)

    def _restore(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- the fixtures ------------------------------------------------------
    def store(self):
        return loop_state.store_for(self.root)

    def client(self):
        return loop_state.LoopClient(self.store())

    def create_store(self):
        ledger.Ledger.create(self.state / "control.db").close()

    def imported(self):
        """Bind in files mode, cross once: the workflow the lead ruled."""
        bound = loopctl.bind(self.spec, workspace=self.workspace,
                             bound_at=1_000_000)
        self.assertEqual(bound["mode"], "files")
        report = loopctl.import_files(self.root, every=True)
        self.assertEqual(report["mode"], "control.db")
        return report

    def bind(self, **kwargs):
        kwargs.setdefault("wait_seconds", WAIT)
        return loopctl.bind(self.spec, workspace=self.workspace,
                            state_root=self.root, bound_at=1_000_000, **kwargs)

    def tick(self):
        return loopctl.tick(self.root)

    def job0(self, wire="65f71599.jsonl"):
        return loopctl.job0(self.state_dir, wires=[str(WIRE_DIR / wire)],
                            cwd_boundary=str(self.workspace),
                            state_root=self.root, wait_seconds=WAIT)

    def decide(self):
        return loopctl.advancement_allowed(self.state_dir, state_root=self.root)


class ControlDb(_Case):
    def test_bind_verify_and_advance_write_the_ledger(self):
        """LED-1: the store is the record, its one snapshot is the board."""
        self.imported()
        self.assertEqual(self.store().mode, "control.db")
        # a rebind is a request; the tick applies it in one unit with its event
        rebind = self.bind()
        self.assertFalse(rebind["applied"], rebind)
        self.tick()
        handle = ledger.Ledger.open(self.state / "control.db")
        self.addCleanup(handle.close)
        conn = handle.connection()
        rows = conn.execute("SELECT loop_id, session_id FROM loop_state"
                            ).fetchall()
        self.assertEqual([(r["loop_id"], r["session_id"]) for r in rows],
                         [(loopctl.loop_id_of(self.state_dir),
                           "session-store")])
        kinds = [(e["kind"], e["entity_type"]) for e in conn.execute(
            "SELECT kind, entity_type FROM events WHERE kind <> 'import' AND "
            "entity_type = 'loop' ORDER BY seq")]
        self.assertEqual(kinds, [("state", "loop")])
        # verify reads the store
        spec = loopctl.spec_for_state(self.state_dir, store=self.store())
        self.assertEqual(loopctl.drift_check(self.state_dir, spec,
                                             state_root=self.root),
                         ("NOMINAL", "ok"))
        run = self.job0()
        self.assertEqual(run["mode"], "control.db")
        self.assertIn(run["exit_code"], (0, 1), run)
        self.tick()
        row = conn.execute("SELECT job0_verdict, stop_keys, revision FROM "
                           "loop_state").fetchone()
        self.assertEqual(row["job0_verdict"], "ESCALATED")
        self.assertTrue(json.loads(row["stop_keys"]))
        allowed, reason = self.decide()
        self.assertFalse(allowed)
        self.assertIn("stops_unresolved", reason)
        gate = conn.execute("SELECT allowed, reason FROM advancement_gate"
                            ).fetchone()
        self.assertEqual((gate["allowed"], gate["reason"]), (0, reason))
        key = json.loads(row["stop_keys"])[0]
        cleared = loopctl.clear_key(self.state_dir, key, "owner reviewed",
                                    state_root=self.root, wait_seconds=WAIT)
        self.assertFalse(cleared["cleared"], cleared)
        self.assertIn("no answer", str(cleared.get("detail")))
        self.tick()
        cleared = loopctl.clear_key(self.state_dir, key, "owner reviewed",
                                    state_root=self.root, wait_seconds=WAIT)
        self.assertFalse(cleared["cleared"], cleared)
        self.tick()
        allowed, reason = self.decide()
        self.assertTrue(allowed, reason)
        self.assertIn("stops_cleared=1", reason)
        status = loopctl.status(self.state_dir, state_root=self.root)
        self.assertEqual(status["mode"], "control.db")
        self.assertFalse(status["snapshot"]["stale"], status)
        self.assertTrue(status["advancement"]["allowed"], status)
        self.assertEqual(status["advancement"]["reason"], reason)
        for name in ("installed.json", "delivered.jsonl", "owner-inbox.jsonl",
                     "job0/last_run.json"):
            self.assertFalse((self.state_dir / name).exists(), name)

    def test_a_root_that_was_not_imported_stays_in_files_mode(self):
        loopctl.bind(self.spec, workspace=self.workspace, bound_at=1_000_000)
        status = loopctl.status(self.state_dir)
        self.assertEqual(status["mode"], "files")
        self.assertTrue((self.state_dir / "installed.json").is_file())
        self.assertFalse((self.root / "store.json").exists())
        with self.assertRaises(SystemExit) as caught:
            loopctl.tick(self.root)
        self.assertIn("no_store", str(caught.exception.code))


class Mode(_Case):
    def test_the_root_is_the_paths_root_and_the_env_keeps_working(self):
        """Carried from S1a: no hard-coded root, and the old variable still wins."""
        saved = {key: os.environ.get(key)
                 for key in ("MODEL_PROCTOR_LOOP_ROOT", "BVH_PATH_LOOP_STATE")}
        try:
            os.environ.pop("MODEL_PROCTOR_LOOP_ROOT", None)
            os.environ["BVH_PATH_LOOP_STATE"] = str(self.tmp / "via-paths")
            self.assertEqual(loopctl.default_state_root(),
                             self.tmp / "via-paths")
            os.environ["MODEL_PROCTOR_LOOP_ROOT"] = str(self.tmp / "via-env")
            self.assertEqual(loopctl.default_state_root(),
                             self.tmp / "via-env")
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertNotIn("C:/Dev/bootstrap-state", LOOPCTL.read_text("utf-8"))

    def test_a_write_outside_the_root_is_refused(self):
        outside = self.tmp.parent / (self.tmp.name + "-outside")
        with self.assertRaises(SystemExit) as caught:
            loopctl._check_path(outside / "control.db", self.root)
        self.assertIn("path_refused", str(caught.exception.code))
        self.assertFalse(outside.exists())


@unittest.skipUnless(PWSH, "pwsh is not installed")
class Gate(_Case):
    def _payload(self, session="session-store"):
        return json.dumps({"tool_name": "Agent", "session_id": session,
                           "tool_input": {}})

    def _env(self, **extra):
        env = dict(os.environ)
        for key in ("KIMI_HOOKS_OFF", "MODEL_PROCTOR_ADVANCEMENT_GATE",
                    "MODEL_PROCTOR_LOOPCTL", "MODEL_PROCTOR_CONTROL_DB"):
            env.pop(key, None)
        env["MODEL_PROCTOR_LOOP_ROOT"] = str(self.root)
        env["MODEL_PROCTOR_PYTHON"] = sys.executable
        env["MODEL_PROCTOR_LOOPCTL"] = str(LOOPCTL)
        env.update(extra)
        return env

    def _gate(self, hook=HOOK, session="session-store", root=None, **extra):
        env = self._env(**extra)
        if root is not None:
            env["MODEL_PROCTOR_LOOP_ROOT"] = str(root)
        return subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(hook)],
            input=self._payload(session), capture_output=True, text=True,
            timeout=180, env=env)

    def _allowed_loop(self):
        """Cross, then a NOMINAL Job 0 (no stop) and the tick that publishes it."""
        self.imported()
        self.job0("benign_tdd.jsonl")
        self.tick()

    def test_a_bound_loop_lets_a_spawn_through_and_an_unbound_one_is_inert(self):
        self._allowed_loop()
        allowed, reason = self.decide()
        self.assertTrue(allowed, reason)
        run = self._gate()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        run = self._gate(session="session-someone-else")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_a_bound_loop_with_a_stale_or_unreadable_snapshot_blocks(self):
        """The case S1a carried: bound, and the board cannot be trusted."""
        self.imported()
        path = state_service.snapshot_path(self.state)
        body = json.loads(path.read_text("utf-8"))
        body["tick_at"] = time.strftime(
            "%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 3600))
        path.write_text(json.dumps(body), encoding="utf-8")
        run = self._gate()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("snapshot_stale", run.stderr)
        path.unlink()
        self.assertEqual(loopctl.advancement_for_session(
            self.root, "session-store"), (False, "snapshot_missing"))
        path.write_text("{not a snapshot", encoding="utf-8")
        run = self._gate()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("snapshot_unreadable", run.stderr)

    def test_the_gate_does_not_grow_by_200ms(self):
        """The gate's variable cost is one `loopctl advancement`; compare it.

        pwsh start-up is the same work in both modes, so it is measured out: the
        decision itself is timed, min of three, interleaved. That the hook
        reaches the decision in both modes is proved by the two tests above.
        """
        files = self.tmp / "files-root"
        files.mkdir()
        state = files / "state"
        state.mkdir()
        spec = spec_for(state, session="session-files")
        loopctl.bind(spec, workspace=self.workspace, bound_at=1_000_000)
        loopctl.job0(state, wires=[str(WIRE_DIR / "benign_tdd.jsonl")],
                     cwd_boundary=str(self.workspace), wait_seconds=WAIT)
        self.assertTrue(loopctl.advancement_allowed(state)[0])
        self._allowed_loop()
        self.assertTrue(self.decide()[0])
        timings = {"files": [], "control": []}
        for _round in range(3):
            for mode, args in (
                    ("files", ["--state-dir", str(state)]),
                    ("control", ["--state-root", str(self.root),
                                 "--session", "session-store"])):
                started = time.monotonic()
                run = subprocess.run(
                    [sys.executable, str(LOOPCTL), "advancement", *args],
                    capture_output=True, text=True, timeout=180, env=self._env())
                timings[mode].append(time.monotonic() - started)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIs(json.loads(run.stdout)["allowed"], True)
        best = {mode: min(times) for mode, times in timings.items()}
        self.assertLessEqual(best["control"] - best["files"], 0.200, timings)


class Import(_Case):
    def test_the_real_tools_import_and_the_old_names_go(self):
        """Point 7: the files the real tools wrote, imported once, field by field."""
        loopctl.bind(self.spec, workspace=self.workspace, bound_at=1_000_000)
        self.job0()
        toasted = loopctl.notify({"session_id": "session-store"},
                                 state_root=self.root, dry_run=True,
                                 at=2_000_000)
        self.assertEqual(toasted["action"], "toasted")
        self.assertFalse(loopctl.advancement_allowed(self.state_dir)[0])
        key = json.loads((self.state_dir / "job0/last_run.json")
                         .read_text("utf-8"))["stop_keys"][0]
        loopctl.clear_key(self.state_dir, key, "owner reviewed", at=2_000_000)
        files_decision = loopctl.advancement_allowed(self.state_dir)
        self.assertTrue(files_decision[0], files_decision)
        files_status = loopctl.status(self.state_dir)
        report = loopctl.import_files(self.root, every=True)
        self.assertEqual(report["mode"], "control.db")
        self.assertEqual(len(report["imported"]), 1)
        unnamed = {name: missing for name, missing
                   in report["imported"][0]["unnamed"].items() if missing}
        self.assertEqual(unnamed, {})
        for name in ("installed.json", "delivered.jsonl", "owner-inbox.jsonl",
                     "job0/last_run.json"):
            self.assertFalse((self.state_dir / name).exists(), name)
            self.assertTrue((self.state_dir / (name + ".imported")).is_file(),
                            name)
        self.assertTrue((self.root / "store.json").is_file())
        handle = ledger.Ledger.open(self.state / "control.db")
        self.addCleanup(handle.close)
        conn = handle.connection()
        row = conn.execute("SELECT * FROM loop_state").fetchone()
        self.assertEqual(row["session_id"], "session-store")
        self.assertEqual(row["job0_verdict"], "ESCALATED")
        self.assertEqual(row["prompt_sha256"], files_status["prompt_sha256"])
        kinds = sorted(r["kind"] for r in conn.execute(
            "SELECT kind FROM loop_findings"))
        self.assertIn("delivered", kinds)
        self.assertIn("cleared", kinds)
        self.assertIn("toast", kinds)
        imports = conn.execute("SELECT COUNT(*) FROM events WHERE "
                              "kind='import'").fetchone()[0]
        self.assertEqual(imports, 4)
        store_decision = loopctl.advancement_allowed(self.state_dir,
                                                     state_root=self.root)
        self.assertEqual(store_decision, files_decision)
        status = loopctl.status(self.state_dir, state_root=self.root)
        self.assertEqual(status["mode"], "control.db")
        self.assertEqual(status["session_id"], files_status["session_id"])
        self.assertEqual(status["prompt_sha256"], files_status["prompt_sha256"])
        self.assertEqual(status["unresolved_stops"], [])
        again = loopctl.import_files(self.root, every=True)
        self.assertEqual(again["mode"], "control.db")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM loop_state"
                                      ).fetchone()[0], 1)

    def test_a_busy_root_refuses_the_crossing_by_name(self):
        loopctl.bind(self.spec, workspace=self.workspace, bound_at=1_000_000)
        (self.state_dir / "lock.json").write_text(json.dumps(
            {"pid": 4242, "acquired_at": loopctl.now_ms(), "ttl_ms": 60000}),
            encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            loopctl.import_files(self.root, every=True)
        self.assertIn("import_refused", str(caught.exception.code))
        self.assertIn("lock", str(caught.exception.code))
        self.assertFalse((self.root / "store.json").exists())


if __name__ == "__main__":
    unittest.main()
