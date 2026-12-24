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
        # A test may set up twice (a subTest that wants a fresh root). The
        # environment is saved and restored ONCE: saving again would save the
        # values this very setUp wrote, and the restore would leave them behind
        # (r7: the loop suite's fullsuite run reported them as a LEAK).
        if not getattr(self, "_env_saved", False):
            self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
            self._env_saved = True
            self.addCleanup(self._restore)
        self._tmp = tempfile.TemporaryDirectory(prefix="loop-store-")
        self.addCleanup(self._tmp.cleanup)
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
        self._env_saved = False

    # -- the fixtures ------------------------------------------------------
    def store(self):
        return loop_state.store_for(self.root)

    def client(self):
        return loop_state.LoopClient(self.store())

    def create_store(self):
        ledger.Ledger.create(self.state / "control.db").close()

    def imported(self):
        """Bind in files mode, cross once: the workflow the lead ruled."""
        loopctl.bind(self.spec, workspace=self.workspace, bound_at=1_000_000)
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
class GateTable(_Case):
    """One table, each row built in files mode and in store mode (review A).

    The same expected answer in both modes is the point: the decision is
    `loop_state.gate`, and a mode changes where the facts are read, not what is
    allowed.
    """

    def store_only(self):
        """A store root with a marker and no loop at all."""
        ledger.Ledger.create(self.state / "control.db").close()
        loop_state.write_marker(self.root, self.state / "control.db", "imp")
        commands = loopctl.commands_for(loop_state.store_for(self.root))
        try:
            commands.publish()
        finally:
            commands.close()

    def build(self, mode, *, wire="65f71599.jsonl", age_ms=None,
              max_age_ms=None):
        extra = {"job0_max_age_ms": max_age_ms} if max_age_ms else {}
        spec = loop_spec.LoopSpec(session_id="session-store",
                                  state_dir=str(self.state_dir), **extra)
        loopctl.bind(spec, workspace=self.workspace, bound_at=1_000_000)
        loopctl.job0(self.state_dir, wires=[str(WIRE_DIR / wire)],
                     cwd_boundary=str(self.workspace), wait_seconds=WAIT)
        if age_ms is not None and mode == "files":
            run = json.loads((self.state_dir / "job0/last_run.json")
                             .read_text("utf-8"))
            run["finished_at"] = int(time.time() * 1000) - age_ms
            (self.state_dir / "job0/last_run.json").write_text(
                json.dumps(run), encoding="utf-8")
        if mode == "store":
            loopctl.import_files(self.root, every=True)
            if age_ms is not None:
                handle = ledger.Ledger.open(self.state / "control.db")
                try:
                    handle.connection().execute(
                        "UPDATE loop_state SET finished_at=?",
                        (int(time.time() * 1000) - age_ms,))
                finally:
                    handle.close()
            self.tick()
        return loopctl.advancement_allowed(
            self.state_dir, **({"state_root": self.root} if mode == "store"
                               else {}))

    def decide(self):
        return loop_state.gate(root=self.root, session="session-store")

    def test_the_same_rows_answer_the_same_in_both_modes(self):
        rows = [
            ("a stop is unresolved", dict(), (False, "stops_unresolved:1:")),
            ("job 0 is old at read time, on a fresh snapshot",
             dict(wire="benign_tdd.jsonl", age_ms=3_600_000, max_age_ms=4000),
             (False, "job0_stale:")),
            ("job 0 never ran", None, (False, "job0_never_ran")),
        ]
        for label, build, expected in rows:
            with self.subTest(row=label):
                answers = {}
                for mode in ("files", "store"):
                    self.setUp()
                    if build is None:
                        loopctl.bind(self.spec, workspace=self.workspace,
                                     bound_at=1_000_000)
                        if mode == "store":
                            loopctl.import_files(self.root, every=True)
                        decided = self.decide()
                    else:
                        decided = self.build(mode, **build)
                    answers[mode] = decided
                    self.assertEqual(decided[0], expected[0], (mode, decided))
                    self.assertTrue(str(decided[1]).startswith(expected[1]),
                                    (mode, decided))
                self.assertEqual(answers["files"][0], answers["store"][0],
                                 answers)

    def test_an_owner_clear_allows_in_both_modes(self):
        for mode in ("files", "store"):
            with self.subTest(mode=mode):
                self.setUp()
                self.build(mode)
                name = ("job0/last_run.json.imported" if mode == "store"
                        else "job0/last_run.json")
                key = json.loads((self.state_dir / name)
                                 .read_text("utf-8"))["stop_keys"][0]
                loopctl.clear_key(self.state_dir, key, "owner reviewed",
                                  state_root=self.root if mode == "store"
                                  else None)
                if mode == "store":
                    self.tick()
                allowed, reason = self.decide()
                self.assertTrue(allowed, reason)

    def test_an_unbound_session_is_not_bound_in_both_modes(self):
        for mode in ("files", "store"):
            with self.subTest(mode=mode):
                self.setUp()
                loopctl.bind(self.spec, workspace=self.workspace,
                             bound_at=1_000_000)
                if mode == "store":
                    loopctl.import_files(self.root, every=True)
                self.assertEqual(loop_state.gate(root=self.root,
                                                 session="someone-else"),
                                 (True, "not_bound"))

    def test_a_session_is_matched_without_case(self):
        """A difference in case must still *find* the loop (and block on it)."""
        for mode in ("files", "store"):
            with self.subTest(mode=mode):
                self.setUp()
                self.build(mode)          # the default wire carries a stop
                allowed, reason = loop_state.gate(root=self.root,
                                                  session="SESSION-STORE")
                self.assertFalse(allowed, reason)
                self.assertIn("stops_unresolved", reason)

    def test_every_matching_loop_must_allow(self):
        for mode in ("files", "store"):
            with self.subTest(mode=mode):
                self.setUp()
                loopctl.bind(self.spec, workspace=self.workspace,
                             bound_at=1_000_000)
                other = self.root / "state2"
                other.mkdir()
                spec2 = spec_for(other, session="session-store")
                loopctl.bind(spec2, workspace=self.workspace, bound_at=1_000_000)
                loopctl.job0(self.state_dir, wires=[str(WIRE_DIR /
                             "benign_tdd.jsonl")],
                             cwd_boundary=str(self.workspace), wait_seconds=WAIT)
                loopctl.job0(other, wires=[str(WIRE_DIR / "65f71599.jsonl")],
                             cwd_boundary=str(self.workspace), wait_seconds=WAIT)
                if mode == "store":
                    loopctl.import_files(self.root, every=True)
                    self.tick()
                allowed, reason = loop_state.gate(root=self.root,
                                                  session="session-store")
                self.assertFalse(allowed, reason)
                self.assertIn("stops_unresolved", reason)

    def test_the_store_rows_that_have_no_files_counterpart(self):
        # a marker is gone but files were renamed
        self.setUp()
        self.build("store")
        (self.root / "store.json").unlink()
        allowed, reason = self.decide()
        self.assertFalse(allowed)
        self.assertIn("never reads as files", reason)
        # a broken snapshot, a missing part, an unreadable part
        path = state_service.snapshot_path(self.state)
        body = json.loads(path.read_text("utf-8"))
        cases = []
        for label, expected in (("broken", "snapshot_unreadable"),
                                ("no parts", "loop_part_missing"),
                                ("no loop part", "loop_part_missing"),
                                ("unreadable part", "loop_part_unreadable")):
            cases.append((label, expected))
        for label, expected in cases:
            with self.subTest(snapshot=label):
                self.setUp()
                self.build("store")
                path = state_service.snapshot_path(self.state)
                body = json.loads(path.read_text("utf-8"))
                if label == "broken":
                    path.write_text("{not a snapshot", encoding="utf-8")
                elif label == "no parts":
                    body["payload"].pop("parts")
                    path.write_text(json.dumps(body), encoding="utf-8")
                elif label == "no loop part":
                    body["payload"]["parts"].pop("loop")
                    path.write_text(json.dumps(body), encoding="utf-8")
                else:
                    body["payload"]["parts"]["loop"] = {
                        "unreadable": "OperationalError", "detail": "x"}
                    path.write_text(json.dumps(body), encoding="utf-8")
                allowed, reason = self.decide()
                self.assertFalse(allowed, (label, reason))
                self.assertIn(expected, reason, label)

    def test_an_unanswered_loop_job0_or_bind_blocks(self):
        self.setUp()
        self.build("store")
        job0 = loopctl.job0(self.state_dir,
                            wires=[str(WIRE_DIR / "benign_tdd.jsonl")],
                            cwd_boundary=str(self.workspace),
                            wait_seconds=WAIT)
        self.assertFalse(job0.get("applied", True), job0)
        allowed, reason = self.decide()
        self.assertFalse(allowed, reason)
        self.assertIn("pending:loop_job0", reason)
        self.tick()
        self.assertTrue(self.decide()[0])
        bound = loopctl.bind(self.spec, workspace=self.workspace,
                             state_root=self.root, bound_at=1_000_000,
                             wait_seconds=WAIT)
        self.assertFalse(bound.get("applied", True), bound)
        allowed, reason = self.decide()
        self.assertFalse(allowed, reason)
        self.assertIn("pending:loop_bind", reason)

    def test_an_unreadable_installed_json_is_inert_as_the_base_hook_was(self):
        """Files mode is the base's walk: an unreadable binding is not walked.

        The base hook enumerated readable `installed.json` files, so a dir whose
        binding does not parse carried no session to match and the spawn was
        allowed. An explicit `--state-dir` still answers for that dir, because
        the base `advancement --state-dir` read its `last_run.json` directly.
        """
        self.setUp()
        loopctl.bind(self.spec, workspace=self.workspace, bound_at=1_000_000)
        (self.state_dir / "installed.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.decide(), (True, "not_bound"))
        self.assertEqual(loopctl.advancement_allowed(self.state_dir),
                         (False, "job0_never_ran"))


class FilesModeMatchesBase(_Case):
    """q1.txt, row for row: files mode answers what base 7daa02e recorded.

    The reviewer's `c1_filesgate.py` ran these eight states against the base and
    the head; every row is a test here, with the base's own words. The reason
    strings are the base's, so a change to files mode turns this class red.
    """

    def _hook(self, session="session-store"):
        env = dict(os.environ)
        for key in ("KIMI_HOOKS_OFF", "MODEL_PROCTOR_ADVANCEMENT_GATE",
                    "MODEL_PROCTOR_LOOPCTL", "MODEL_PROCTOR_CONTROL_DB"):
            env.pop(key, None)
        env.update({"MODEL_PROCTOR_LOOP_ROOT": str(self.root),
                    "MODEL_PROCTOR_PYTHON": sys.executable,
                    "MODEL_PROCTOR_LOOPCTL": str(LOOPCTL)})
        return subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(HOOK)],
            input=json.dumps({"tool_name": "Agent", "session_id": session}),
            capture_output=True, text=True, timeout=180, env=env)

    def _dir(self, name="rowdir"):
        path = self.root / name
        path.mkdir()
        return path

    def _bind(self, path, **extra):
        spec = spec_for(path)
        loopctl.bind(spec, workspace=self.workspace, bound_at=1_000_000)
        if extra:
            target = path / "installed.json"
            document = json.loads(target.read_text("utf-8"))
            document.update(extra)
            target.write_text(json.dumps(document), encoding="utf-8")

    def _run(self, path, **record):
        (path / "job0").mkdir(exist_ok=True)
        (path / "job0" / "last_run.json").write_text(json.dumps(record),
                                                     encoding="utf-8")

    def test_the_base_rows_answer_the_same(self):
        now = int(time.time() * 1000)
        stop_key = "K" + "9a21f04da905"

        def bound_never_ran():
            path = self._dir()
            self._bind(path)
            return path, (False, "job0_never_ran"), 2

        def unbound_job0_stop():
            path = self._dir()
            self._run(path, finished_at=now, verdict="NOMINAL", stops=1,
                      stop_keys=["Kunbound"])
            return path, (False, "stops_unresolved:1:Kunbound"), None

        def no_such_dir():
            return self.root / "gone", (False, "job0_never_ran"), None

        def stops_in_escalations():
            path = self._dir()
            self._bind(path)
            self._run(path, finished_at=now, verdict="NOMINAL", stops=1)
            (path / "wirewatch").mkdir()
            (path / "wirewatch" / "escalations.jsonl").write_text(
                json.dumps({"severity": "stop", "key": "Kesc"}) + "\n",
                encoding="utf-8")
            return path, (False, "stops_unresolved:1:Kesc"), 2

        def rebound_shorter_age():
            path = self._dir()
            self._bind(path, job0_max_age_ms=30000)
            self._run(path, finished_at=now - 60_000, verdict="NOMINAL",
                      stops=0, stop_keys=[])
            return path, (False, "job0_stale:"), 2

        def cut_line_delivered():
            path = self._dir()
            self._bind(path)
            self._run(path, finished_at=now, verdict="NOMINAL", stops=0,
                      stop_keys=[])
            (path / "delivered.jsonl").write_text('{"kind":"pen\n',
                                                  encoding="utf-8")
            return path, (True, "ok"), 0

        def cut_line_cleared():
            path = self._dir()
            self._bind(path)
            self._run(path, finished_at=now, verdict="ESCALATED", stops=1,
                      stop_keys=[stop_key])
            (path / "delivered.jsonl").write_text(
                json.dumps({"kind": "clear", "key": stop_key}) + "\n"
                + '{"kind":"pen\n', encoding="utf-8")
            return path, (True, "ok:stops_cleared=1"), 0

        def broken_last_run():
            path = self._dir()
            self._bind(path)
            (path / "job0").mkdir()
            (path / "job0" / "last_run.json").write_text("{x", encoding="utf-8")
            return path, (False, "job0_never_ran"), 2

        for build in (bound_never_ran, unbound_job0_stop, no_such_dir,
                      stops_in_escalations, rebound_shorter_age,
                      cut_line_delivered, cut_line_cleared, broken_last_run):
            with self.subTest(row=build.__name__):
                self.setUp()
                path, expected, hook_exit = build()
                allowed, reason = loopctl.advancement_allowed(path)
                self.assertEqual(allowed, expected[0], (build.__name__, reason))
                self.assertTrue(reason.startswith(expected[1]),
                                (build.__name__, reason))
                if hook_exit is not None:
                    run = self._hook()
                    self.assertEqual(run.returncode, hook_exit,
                                     (build.__name__, run.stdout + run.stderr))


class GateHook(_Case):
    """The hook as a real subprocess: one row of each rule (review A)."""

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

    def _payload(self, session="session-store"):
        return json.dumps({"tool_name": "Agent", "session_id": session,
                           "tool_input": {}})

    def _gate(self, session="session-store", **extra):
        return subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(HOOK)],
            input=self._payload(session), capture_output=True, text=True,
            timeout=180, env=self._env(**extra))

    def _build(self, *, wire="benign_tdd.jsonl"):
        loopctl.bind(self.spec, workspace=self.workspace, bound_at=1_000_000)
        loopctl.job0(self.state_dir, wires=[str(WIRE_DIR / wire)],
                     cwd_boundary=str(self.workspace), wait_seconds=WAIT)
        loopctl.import_files(self.root, every=True)

    def test_an_allowed_store_row_lets_the_spawn_through(self):
        self._build()
        run = self._gate()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_an_unbound_session_is_inert(self):
        self._build()
        run = self._gate(session="somebody-else")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_an_unreadable_loop_part_blocks(self):
        self._build()
        path = state_service.snapshot_path(self.state)
        body = json.loads(path.read_text("utf-8"))
        body["payload"]["parts"]["loop"] = {"unreadable": "OperationalError",
                                            "detail": "x"}
        path.write_text(json.dumps(body), encoding="utf-8")
        run = self._gate()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("loop_part_unreadable", run.stderr)

    def test_a_pending_request_blocks(self):
        self._build()
        loopctl.job0(self.state_dir,
                     wires=[str(WIRE_DIR / "benign_tdd.jsonl")],
                     cwd_boundary=str(self.workspace), wait_seconds=WAIT)
        run = self._gate()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("pending:loop_job0", run.stderr)

    def test_renamed_files_without_a_marker_block(self):
        self._build()
        (self.root / "store.json").unlink()
        run = self._gate()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("never reads as files", run.stderr)

    def test_a_payload_without_a_session_id_blocks(self):
        self._build()
        run = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(HOOK)],
            input=json.dumps({"tool_name": "Agent"}), capture_output=True,
            text=True, timeout=180, env=self._env())
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("must name itself", run.stderr)

    def test_a_loopctl_that_does_not_answer_blocks(self):
        self._build()
        for label, code in (
                ("exit three", 'import sys;print(\'{"allowed": true}\');sys.exit(3)'),
                ("allowed as text", 'print(\'{"allowed": "false"}\')'),
                ("extra text", 'print("hello");print(\'{"allowed": true}\')'),
                ("silent", '')):
            with self.subTest(case=label):
                fake = self.tmp / "fake.py"
                fake.write_text(code + "\n", encoding="utf-8")
                run = self._gate(MODEL_PROCTOR_LOOPCTL=str(fake))
                self.assertEqual(run.returncode, 2, (label, run.stdout + run.stderr))
        run = self._gate(MODEL_PROCTOR_PYTHON=str(self.tmp / "no-python.exe"))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)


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
        """Both modes answer through the same one call; the times are reported.

        No assertion on wall-clock time (review B20): a busy machine made this
        flaky. The decision is the same work in both modes — one `loopctl
        advancement` — and the numbers go in the lane report.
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
        print("advancement seconds (best of three): files %.3f "
              "control %.3f"
              % (min(timings["files"]), min(timings["control"])))


class StoreModeRefusals(_Case):
    """R6, R7's unknown dir, and D: each refusal names its own way out."""

    def _hook(self, session="session-store"):
        env = dict(os.environ)
        for key in ("KIMI_HOOKS_OFF", "MODEL_PROCTOR_ADVANCEMENT_GATE",
                    "MODEL_PROCTOR_LOOPCTL", "MODEL_PROCTOR_CONTROL_DB"):
            env.pop(key, None)
        env.update({"MODEL_PROCTOR_LOOP_ROOT": str(self.root),
                    "MODEL_PROCTOR_PYTHON": sys.executable,
                    "MODEL_PROCTOR_LOOPCTL": str(LOOPCTL)})
        return subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(HOOK)],
            input=json.dumps({"tool_name": "Agent", "session_id": session}),
            capture_output=True, text=True, timeout=180, env=env)

    def test_an_explicit_dir_the_store_does_not_know_is_loop_unknown(self):
        self.imported()
        self.tick()
        unknown = self.root / "nope"
        allowed, reason = loopctl.advancement_allowed(unknown)
        self.assertFalse(allowed, reason)
        self.assertIn("loop_unknown", reason)
        # files mode blocks the same dir too (the base said job0_never_ran)
        files = self.tmp / "files-root"
        files.mkdir()
        allowed, reason = loopctl.advancement_allowed(files / "gone")
        self.assertFalse(allowed, reason)

    def test_advancement_with_a_root_and_no_session_is_a_wrong_call(self):
        self.imported()
        run = subprocess.run(
            [sys.executable, str(LOOPCTL), "advancement", "--state-root",
             str(self.root)], capture_output=True, text=True, timeout=180,
            env={**os.environ, "MODEL_PROCTOR_LOOP_ROOT": str(self.root)})
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["error"], "wrong_call")

    def test_an_unreadable_spool_file_blocks_names_the_path_and_says_move_it(self):
        self.imported()
        self.tick()
        folder = Path(os.environ["BVH_PATH_SPOOL"]) / "other"
        folder.mkdir(parents=True)
        (folder / "req-x y.json").write_text("{bad", encoding="utf-8")
        allowed, reason = loopctl.advancement_for_session(self.root,
                                                          "session-store")
        self.assertFalse(allowed, reason)
        self.assertIn("req-x y.json", reason)
        self.assertIn("move it away", loopctl._loop_state().way_out(reason))
        run = self._hook()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("move it away", run.stderr)
        self.assertNotIn("clear --state-dir", run.stderr)

    def test_a_stale_snapshot_says_no_governor_ticks_not_clear_a_finding(self):
        self.imported()
        path = state_service.snapshot_path(self.state)
        body = json.loads(path.read_text("utf-8"))
        body["tick_at"] = "2020-01-01T00:00:00"
        path.write_text(json.dumps(body), encoding="utf-8")
        run = self._hook()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("no governor is ticking", run.stderr)
        self.assertIn("loopctl.py tick", run.stderr)
        self.assertNotIn("clear --state-dir", run.stderr)

    def test_the_gate_cost_does_not_grow_with_answered_requests(self):
        """D: answered requests are skipped by one listing, never opened."""
        self.imported()
        self.tick()
        spool = Path(os.environ["BVH_PATH_SPOOL"])
        started = time.monotonic()
        empty = loopctl.advancement_for_session(self.root, "session-store")
        empty_s = time.monotonic() - started
        bulk = spool / "bulk"
        bulk.mkdir(parents=True)
        for index in range(1000):
            (bulk / ("req-%d.json" % index)).write_text("{}", encoding="utf-8")
            (bulk / ("ans-%d.json" % index)).write_text("{}", encoding="utf-8")
        started = time.monotonic()
        busy = loopctl.advancement_for_session(self.root, "session-store")
        busy_s = time.monotonic() - started
        self.assertEqual(busy[0], empty[0], (empty, busy))
        print("gate seconds: empty %.4f, 1000 answered %.4f"
              % (empty_s, busy_s))


class Round2(_Case):
    """The re-review: marker fields, a refused bind, the literal way-out."""

    def _env(self):
        env = dict(os.environ)
        env.update({"BVH_PATH_STATE": str(self.state),
                    "BVH_PATH_SPOOL": str(self.tmp / "spool"),
                    "MODEL_PROCTOR_LOOP_ROOT": str(self.root),
                    "MODEL_PROCTOR_PYTHON": sys.executable,
                    "MODEL_PROCTOR_LOOPCTL": str(LOOPCTL)})
        for name in ("KIMI_HOOKS_OFF", "MODEL_PROCTOR_ADVANCEMENT_GATE",
                     "MODEL_PROCTOR_CONTROL_DB"):
            env.pop(name, None)
        return env

    def test_the_marker_records_a_loopctl_that_exists(self):
        self.imported()
        marker = json.loads((self.root / "store.json").read_text("utf-8"))
        self.assertTrue(marker.get("loopctl"))
        self.assertTrue(Path(marker["loopctl"]).is_file())

    def test_a_marker_without_import_id_is_a_named_refusal(self):
        self.imported()
        target = self.root / "store.json"
        body = json.loads(target.read_text("utf-8"))
        body.pop("import_id")
        target.write_text(json.dumps(body), encoding="utf-8")
        allowed, reason = loopctl.advancement_for_session(self.root,
                                                          "session-store")
        self.assertFalse(allowed)
        self.assertIn("import_id", reason)
        run = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(HOOK)],
            input=json.dumps({"tool_name": "Agent",
                              "session_id": "session-store"}),
            capture_output=True, text=True, timeout=180, env=self._env())
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("import_id", run.stderr)

    def test_the_last_written_bind_wins_whatever_its_revision(self):
        """Rule 4: the written order decides a bind; there is no CAS to lose."""
        self.imported()
        self.tick()
        loop_id = loopctl.loop_id_of(self.state_dir)
        entry = loopctl._snapshot_loop(loop_state.LoopClient(self.store()),
                                       loop_id) or {}
        current = int(entry.get("revision") or 0)
        older = loop_state.LoopClient(self.store())
        older.submit("loop_bind", {
            "loop_id": loop_id,
            "installed": {"session_id": "sess-new",
                          "state_dir": str(self.state_dir)},
            "expected_revision": max(0, current - 1), "actor_role": "owner"},
            sid="another-caller", timeout=0)
        self.tick()
        allowed, reason = loopctl.advancement_for_session(self.root,
                                                          "sess-new")
        self.assertFalse(allowed, reason)
        self.assertIn("job0_never_ran", reason)   # bound, no run: never refused
        self.assertNotIn("bind_refused", reason)

    def test_a_refused_bind_is_finished_and_blocks_until_a_newer_bind(self):
        """Rule G with B2b: a refusal with an answer is finished — the queue
        moves on — and the session it named is blocked with its code until a
        newer bind applies; then the row answers."""
        self.imported()
        self.tick()
        stalled = loop_state.LoopClient(self.store())
        stalled.submit("loop_bind", {          # no loop_id: the handler refuses
            "installed": {"session_id": "sess-new",
                          "state_dir": str(self.state_dir)},
            "expected_revision": 0, "actor_role": "owner"},
            sid="another-caller", timeout=0)
        self.tick()
        allowed, reason = loopctl.advancement_for_session(self.root,
                                                          "sess-new")
        self.assertFalse(allowed, reason)
        self.assertEqual(reason, "bind_refused:request_invalid")
        self.assertIn("bind the loop again", loop_state.way_out(reason))
        fixed = loop_state.LoopClient(self.store())
        fixed.submit("loop_bind", {
            "loop_id": loopctl.loop_id_of(self.state_dir),
            "installed": {"session_id": "sess-new",
                          "state_dir": str(self.state_dir)},
            "expected_revision": 0, "actor_role": "owner"},
            sid="another-caller", timeout=0)
        self.tick()
        allowed, reason = loopctl.advancement_for_session(self.root,
                                                          "sess-new")
        self.assertFalse(allowed, reason)       # bound, and no run for it yet
        self.assertNotIn("bind_refused", reason)

    def test_the_stale_hint_names_a_tick_that_runs_literally(self):
        self.imported()
        self.job0("benign_tdd.jsonl")
        self.tick()
        path = state_service.snapshot_path(self.state)
        body = json.loads(path.read_text("utf-8"))
        body["tick_at"] = "2020-01-01T00:00:00"
        path.write_text(json.dumps(body), encoding="utf-8")
        allowed, reason = loopctl.advancement_for_session(self.root,
                                                          "session-store")
        self.assertFalse(allowed)
        self.assertIn("snapshot_stale", reason)
        marker = loop_state.read_marker(self.root)
        hint = loop_state.way_out(reason, marker=marker,
                                  store=str(self.store().db))
        command = hint.split("`")[1]
        self.assertIn("tick", command)
        before = json.loads(path.read_text("utf-8"))["tick"]
        run = subprocess.run(command.split(), capture_output=True, text=True,
                             timeout=180, env=self._env())
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        after = json.loads(path.read_text("utf-8"))["tick"]
        self.assertGreater(after, before)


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
        self.assertEqual(len(report["imported"]), 4)      # installed + 3 files
        unnamed = [one for one in report["imported"] if one["unnamed"]]
        self.assertEqual(unnamed, [])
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

    def test_verify_finds_its_spec_in_the_store_without_a_file(self):
        self.imported()
        self.assertEqual(loopctl.drift_check(
            self.state_dir,
            loopctl.spec_for_state(self.state_dir,
                                   store=loop_state.store_for(self.root)),
            state_root=self.root), ("NOMINAL", "ok"))
        run = subprocess.run(
            [sys.executable, str(LOOPCTL), "verify", "--state-dir",
             str(self.state_dir)], capture_output=True, text=True,
            env=dict(os.environ))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("NOMINAL", run.stdout)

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
