#!/usr/bin/env python3
"""Dispatch journal + status stall detector (#73, RCCA corrective C1/C2).

C1: `dispatch` journals a dispatch_open line BEFORE the delegate spawn and a
    dispatch_finished line after, append-only; a runner that dies mid-dispatch
    leaves the open entry behind, and the next dispatch flags entries past the
    delegate ceiling (timeout + 120s) as orphaned instead of losing them.
C2: `status` reports last-activity age, stall_suspected, open/orphaned journal
    entries, and the last receipt's dispatch_seq/nondiscriminating flag, so a
    resumed leader gets a dead-run verdict in one shot.
C3: a zero-dispatch or nondiscriminating green is visible on status without
    opening state.json / the receipt by hand.

Run: python -m unittest discover -s runner/tests -v
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "runner" / "runner.py"
FAKE_WORKER = Path(__file__).resolve().parent / "fake_worker.py"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hermetic_scratch  # noqa: E402  (#115: keep dispatch scratch in temp)
hermetic_scratch.install()

BUGGY = 'def sum_to_n(n):\n    return sum(range(1, n))\n'
FIXED = 'def sum_to_n(n):\n    return sum(range(1, n + 1))\n'
CHECK = (
    'import sys, os\n'
    'sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n'
    'from math_utils import sum_to_n\n'
    'assert sum_to_n(5) == 15, f"sum_to_n(5)={sum_to_n(5)}, expected 15"\n'
    'print("PASS")\n'
)


def run_runner(*argv, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    r = subprocess.run([sys.executable, str(RUNNER), *argv],
                       capture_output=True, text=True, env=env, timeout=120)
    out = json.loads(r.stdout) if r.stdout.strip() else {}
    return r.returncode, out


def make_task(tmp, task_id="t1"):
    task = {
        "task_id": task_id,
        "prompt": "Fix the bug.",
        "features": {"bounded": True, "known_location": True,
                     "objective_acceptance": True},
        "scope": ["math_utils.py"],
        "verifier": {"argv": ["{python}", "check.py"]},
        "budget": {"max_dispatches": 4, "max_stagnant": 3, "timeout_s": 60},
    }
    p = Path(tmp) / "task.json"
    p.write_text(json.dumps(task), encoding="utf-8")
    return str(p)


def make_workspace(tmp):
    ws = Path(tmp) / "ws"
    ws.mkdir()
    (ws / "math_utils.py").write_text(BUGGY, encoding="utf-8")
    (ws / "check.py").write_text(CHECK, encoding="utf-8")
    return str(ws)


def state_dir_for(ws):
    """Replicate runner._state_root's default layout for assertions."""
    ws = Path(ws).resolve()
    key = re.sub(r"[^A-Za-z0-9_.-]+", "_", ws.name)
    digest = hashlib.sha256(str(ws).encode("utf-8")).hexdigest()[:8]
    return ws.parent / ".runner-state" / f"{key}-{digest}"


def journal_lines(sdir):
    jr = Path(sdir) / "journal.jsonl"
    if not jr.is_file():
        return []
    return [json.loads(ln) for ln in jr.read_text(encoding="utf-8").splitlines()
            if ln.strip()]


class DispatchJournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runner-journal-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _setup_ready(self):
        ws = make_workspace(self.tmp)
        task = make_task(self.tmp)
        rc, out = run_runner("init", "--workspace", ws, "--task", task)
        self.assertEqual(rc, 0, out)
        return ws, task, Path(out["state_dir"])

    # ── C1/A1: journal pairs open/finished by dispatch_id ────────────────
    def test_journal_records_open_and_finished(self):
        ws, task, sdir = self._setup_ready()
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER))
        self.assertEqual(rc, 0, out)
        lines = [e for e in journal_lines(sdir)
                 if e["event"].startswith("dispatch")]
        self.assertEqual([e["event"] for e in lines],
                         ["dispatch_open", "dispatch_finished"])
        self.assertEqual(lines[0]["dispatch_seq"], 0)
        self.assertEqual(lines[0]["agent"], "marathon-worker")
        # A1: open and finished repeat the same minted dispatch_id.
        self.assertEqual(lines[0]["dispatch_id"], lines[1]["dispatch_id"])
        self.assertEqual(out["dispatch_id"], lines[0]["dispatch_id"])
        self.assertEqual(lines[1]["envelope_status"], "completed")

    # ── C1: a crashed runner's open entry is flagged, never silent ──────
    def test_orphaned_open_dispatch_is_surfaced(self):
        ws, task, sdir = self._setup_ready()
        # Hand-write the crash signature: dispatch_open, no finished pair,
        # started well past the delegate ceiling (timeout 60 + 120).
        started = time.strftime("%Y-%m-%dT%H:%M:%S",
                                time.localtime(time.time() - 7200))
        (sdir / "journal.jsonl").write_text(
            json.dumps({"journal_seq": 0, "event": "dispatch_open",
                        "task_id": "t1", "dispatch_id": "crash-id-1",
                        "dispatch_seq": 0,
                        "agent": "substantial-worker", "timeout_s": 60,
                        "runner_pid": 999999, "at": started}) + "\n",
            encoding="utf-8")

        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        self.assertIn("crash-id-1", out["orphaned_dispatch_ids"], out)

        # The next legal dispatch surfaces the orphan too, and still proceeds
        # (A6: advisory only — no refusal, no non-zero exit).
        env = {"FAKE_WORKER_WRITE": "math_utils.py", "FAKE_WORKER_CONTENT": FIXED}
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER), env_extra=env)
        self.assertEqual(rc, 0, out)
        self.assertIn("crash-id-1", out["journal_orphans"], out)
        seqs = [e["orphaned_dispatch_id"] for e in journal_lines(sdir)
                if e["event"] == "dispatch_orphaned"]
        self.assertEqual(seqs, ["crash-id-1"])

    # ── A6: an acked orphan stops re-reporting ──────────────────────────
    def test_orphan_ack_stops_reReporting(self):
        ws, task, sdir = self._setup_ready()
        started = time.strftime("%Y-%m-%dT%H:%M:%S",
                                time.localtime(time.time() - 7200))
        (sdir / "journal.jsonl").write_text(
            json.dumps({"journal_seq": 0, "event": "dispatch_open",
                        "task_id": "t1", "dispatch_id": "crash-id-1",
                        "dispatch_seq": 0, "agent": "substantial-worker",
                        "timeout_s": 60, "runner_pid": 999999,
                        "at": started}) + "\n",
            encoding="utf-8")
        rc, out = run_runner("status", "--workspace", ws)
        self.assertIn("crash-id-1", out["orphaned_dispatch_ids"], out)
        rc, out = run_runner("journal", "--workspace", ws, "--ack", "crash-id-1")
        self.assertEqual(rc, 0, out)
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(out["orphaned_dispatch_ids"], [], out)

    # ── #105: payload-emitted progress lands in the journal ──────────────
    def test_payload_heartbeat_is_journaled(self):
        # FAKE_WORKER_SLEEP=11 spans one 10s runner heartbeat tick, so the
        # dispatch-loop drain fires mid-run; the final drain dedupes.
        # (One ~11s test; the honest cost of exercising the real poll loop.)
        ws, task, sdir = self._setup_ready()
        env = {"FAKE_WORKER_HEARTBEAT": "1", "FAKE_WORKER_SLEEP": "11"}
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER), env_extra=env)
        self.assertEqual(rc, 0, out)
        prog = [e for e in journal_lines(sdir)
                if e["event"] == "dispatch_progress"]
        self.assertTrue(prog, "expected dispatch_progress records")
        self.assertEqual(prog[0]["stage"], "intake")
        stages = {e["stage"] for e in prog}
        self.assertEqual(stages, {"intake", "implement"})
        fin = [e for e in journal_lines(sdir)
               if e["event"] == "dispatch_finished"]
        self.assertEqual(fin[0]["payload_heartbeats"], len(prog))
        self.assertEqual(fin[0]["payload_heartbeat_status"], "ok")
        # Runner-generated heartbeats are untouched (the liveness floor).
        beats = [e for e in journal_lines(sdir)
                 if e["event"] == "dispatch_heartbeat"]
        self.assertTrue(beats, "runner heartbeat cadence must not regress")

    def test_payload_heartbeat_absent_means_no_data(self):
        ws, task, sdir = self._setup_ready()
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER))
        self.assertEqual(rc, 0, out)
        self.assertEqual([e for e in journal_lines(sdir)
                          if e["event"] == "dispatch_progress"], [])
        fin = [e for e in journal_lines(sdir)
               if e["event"] == "dispatch_finished"]
        self.assertEqual(fin[0]["payload_heartbeats"], 0)
        self.assertEqual(fin[0]["payload_heartbeat_status"], "absent")

    # ── A1: a torn trailing line is reported, never fatal ───────────────
    def test_torn_tail_reported_not_fatal(self):
        ws, task, sdir = self._setup_ready()
        with open(sdir / "journal.jsonl", "a", encoding="utf-8") as f:
            f.write('{"event": "dispatch_open", "dispatch_id": "torn')  # no \n
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["journal_tail_corrupt"], out)

    # ── C1: finished entries close their opens, even on provider failure ─
    def test_timeout_leaves_a_finished_pair(self):
        ws, task, sdir = self._setup_ready()
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER),
                             env_extra={"FAKE_WORKER_MODE": "timeout"})
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["envelope_status"], "timeout")
        events = [e["event"] for e in journal_lines(sdir)
                  if e["event"].startswith("dispatch")]
        self.assertEqual(events, ["dispatch_open", "dispatch_finished"])
        self.assertEqual(journal_lines(sdir)[-1]["envelope_status"], "timeout")

    # ── TOOL-035: kill evidence rides the journal, state, and status ────
    def test_kill_evidence_propagates_to_journal_state_and_status(self):
        ws, task, sdir = self._setup_ready()
        evidence = {"schema_version": 1, "kill_reason": "condition_met_stall",
                    "predicate": {"heartbeat_stale": True,
                                  "progress_flat": True,
                                  "stacks_identical": True,
                                  "abstain": None},
                    "stack_captures": [{"seq": 1, "ok": True,
                                        "signature": "aaa"},
                                       {"seq": 2, "ok": True,
                                        "signature": "aaa"}],
                    "extensions_used": 0}
        env = {"FAKE_WORKER_MODE": "timeout",
               "FAKE_WORKER_KILL_EVIDENCE": json.dumps(evidence)}
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER), env_extra=env)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["envelope_status"], "timeout")
        finished = [e for e in journal_lines(sdir)
                    if e["event"] == "dispatch_finished"]
        self.assertEqual(finished[-1]["kill_evidence"]["kill_reason"],
                         "condition_met_stall")
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["last_kill_evidence"]["kill_reason"],
                         "condition_met_stall")

    def test_dispatch_without_kill_evidence_journals_null(self):
        ws, task, sdir = self._setup_ready()
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER))
        self.assertEqual(rc, 0, out)
        finished = [e for e in journal_lines(sdir)
                    if e["event"] == "dispatch_finished"]
        self.assertIn("kill_evidence", finished[-1])
        self.assertIsNone(finished[-1]["kill_evidence"])
        rc, out = run_runner("status", "--workspace", ws)
        self.assertIsNone(out["last_kill_evidence"])

    # ── B1 (S2-P12 review): files mode reads the journal, not the mtime ──
    def test_status_reads_the_journal_file_for_the_stall_clock(self):
        ws, task, sdir = self._setup_ready()
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER))
        self.assertEqual(rc, 0, out)
        path = sdir / "journal.jsonl"
        text = path.read_text(encoding="utf-8")
        path.write_text(re.sub(r'"at": "\d{4}-\d\d-\d\dT[^"]*"',
                              '"at": "2020-01-01T00:00:00"', text),
                        encoding="utf-8")
        os.utime(sdir / "state.json")          # fresh, and it must not matter
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["stall_suspected"], out)
        self.assertEqual(out["journal_source"], "files")
        self.assertEqual(out["journal_state"], "files")
        self.assertGreater(out["journal_events"], 0)
        self.assertEqual(out["open_journal_ids"], [])

    # ── B19 (S2-P12 review): a moved journal needs a store named ─────────
    def test_a_moved_journal_without_a_store_refuses_by_name(self):
        ws, task, sdir = self._setup_ready()
        rc, out = run_runner("dispatch", "--workspace", ws, "--task", task,
                             "--delegate", str(FAKE_WORKER))
        self.assertEqual(rc, 0, out)
        (sdir / "journal.jsonl").rename(sdir / "journal.jsonl.imported")
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["error"], "journal_imported_without_store")
        self.assertIn("journal.jsonl.imported", out["imported"])
        self.assertFalse((sdir / "journal.jsonl").exists(),
                         "the command wrote the file it said was moved")

    # ── C2: status is a one-shot dead-run detector ──────────────────────
    def test_status_stall_detector(self):
        ws, task, sdir = self._setup_ready()
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        self.assertFalse(out["stall_suspected"], out)
        self.assertEqual(out["open_journal_ids"], [])
        self.assertEqual(out["orphaned_dispatch_ids"], [])

        # Age every activity trace beyond the stall threshold.
        aged = time.time() - (out["stall_after_seconds"] + 600)
        os.utime(sdir / "state.json", (aged, aged))
        rc, out = run_runner("status", "--workspace", ws)
        self.assertTrue(out["stall_suspected"], out)
        self.assertGreater(out["seconds_since_last_event"],
                           out["stall_after_seconds"])

    # ── C3: the last receipt's verdict is visible without opening files ─
    def test_status_surfaces_last_receipt(self):
        ws, task, sdir = self._setup_ready()
        env = {"FAKE_WORKER_WRITE": "math_utils.py", "FAKE_WORKER_CONTENT": FIXED}
        run_runner("dispatch", "--workspace", ws, "--task", task,
                   "--delegate", str(FAKE_WORKER), env_extra=env)
        run_runner("verify", "--workspace", ws, "--task", task)
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["last_receipt"]["passed"], out)
        self.assertEqual(out["last_receipt"]["dispatch_seq"], 1)
        # Back-compat: raw state keys stay readable at top level.
        self.assertEqual(out["reinit_count"], 0)
        self.assertIn("budget", out)


    # ── A3: a zero-dispatch nondiscriminating green refuses by default ──
    def test_zero_dispatch_accept_is_gated(self):
        ws = Path(make_workspace(self.tmp))
        (ws / "math_utils.py").write_text(FIXED, encoding="utf-8")
        task = make_task(self.tmp)
        rc, out = run_runner("init", "--workspace", str(ws), "--task", task)
        self.assertEqual(rc, 0, out)
        # No dispatches: verify is the baseline run and goes green on the
        # unmodified init tree — exactly the S4 receipt shape.
        rc, out = run_runner("verify", "--workspace", ws, "--task", task)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["verifier_nondiscriminating"], out)
        rc, out = run_runner("accept", "--workspace", ws, "--task", task)
        self.assertNotEqual(rc, 0)
        self.assertTrue(out["reason"].startswith(
            "zero_dispatch_nondiscriminating_receipt"), out)
        # A3: the reviewed-decision override works and is counted on state.
        rc, out = run_runner("accept", "--workspace", ws, "--task", task,
                             "--allow-zero-dispatch")
        self.assertEqual(rc, 0, out)
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(out["allow_zero_dispatch_count"], 1)

    # ── #105/#109: status surfaces payload progress, degrades, never refuses ──
    def _open_with_heartbeat(self, hb_text):
        """Hand-write a fresh open dispatch plus its heartbeat file (the
        crash-signature idiom from test_orphaned_open_dispatch_is_surfaced)."""
        ws, task, sdir = self._setup_ready()
        started = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        (sdir / "journal.jsonl").write_text(
            json.dumps({"journal_seq": 0, "event": "dispatch_open",
                        "task_id": "t1", "dispatch_id": "live-1",
                        "dispatch_seq": 0, "agent": "substantial-worker",
                        "timeout_s": 60, "runner_pid": 999999,
                        "at": started}) + "\n",
            encoding="utf-8")
        hb_dir = sdir / "heartbeats"
        hb_dir.mkdir()
        (hb_dir / "live-1.jsonl").write_text(hb_text, encoding="utf-8")
        return ws

    def test_status_reports_payload_progress(self):
        now = time.time()
        ws = self._open_with_heartbeat(json.dumps({
            "v": 1, "ts": time.strftime("%Y-%m-%dT%H:%M:%S",
                                        time.localtime(now)),
            "epoch": now, "pid": 4321, "seq": 3, "dispatch_id": "live-1",
            "stage": "verify", "sub_stage": None,
            "counters": {"tests_run": 12}}) + "\n")
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        p = out["payload_progress"]["live-1"]
        self.assertEqual(p["status"], "ok")
        self.assertEqual(p["stage"], "verify")
        self.assertEqual(p["counters"], {"tests_run": 12})
        self.assertLess(p["age_seconds"], 60)
        self.assertFalse(out["measurement_degraded"])
        self.assertEqual(out["degraded_components"], [])

    def test_status_degrades_on_corrupt_heartbeat(self):
        ws = self._open_with_heartbeat('garbage\n{"v":1\n')
        rc, out = run_runner("status", "--workspace", ws)
        # Abstain + report: exit 0, verdict present, degradation named.
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["payload_progress"]["live-1"]["status"], "corrupt")
        self.assertTrue(out["measurement_degraded"])
        self.assertIn("payload_progress", out["degraded_components"])

    def test_status_reports_stale_payload_without_killing_verdict(self):
        old = time.time() - 3600
        ws = self._open_with_heartbeat(json.dumps({
            "v": 1, "ts": time.strftime("%Y-%m-%dT%H:%M:%S",
                                        time.localtime(old)),
            "epoch": old, "pid": 4321, "seq": 1, "dispatch_id": "live-1",
            "stage": "implement", "sub_stage": None, "counters": {}}) + "\n")
        rc, out = run_runner("status", "--workspace", ws)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["payload_progress"]["live-1"]["status"], "stale")
        # Silence is a reported signal, NOT broken measurement and NOT death.
        self.assertFalse(out["measurement_degraded"])


class ControlDbJournalTest(unittest.TestCase):
    """S2-P12: the same journal on the governor's store, through the real runner.

    The store is named (`MODEL_PROCTOR_CONTROL_DB`), so the rest of this suite
    stays on the files. What this pins:
      * `dispatch_open` must be applied before the spawn: with no governor
        ticking, the dispatch refuses by name and nothing is spawned;
      * with a ticker (the governor, in miniature: `StateCommands.take()` with
        the loop's handlers) every line lands in `journal_entries` with its
        ledger event, and `journal.jsonl` is never written;
      * `status` reads the store and says which source it read.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runner-store-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = make_workspace(self.tmp)
        self.task = make_task(self.tmp)
        self.sdir = state_dir_for(self.ws)
        self.state = Path(self.tmp) / "state"
        self.state.mkdir()
        self.db = self.state / "control.db"
        self.spool = Path(self.tmp) / "spool"
        saved = os.environ.get("MODEL_PROCTOR_CONTROL_DB")
        os.environ["MODEL_PROCTOR_CONTROL_DB"] = str(self.db)
        self.addCleanup(self._restore_env, saved)
        sys.path.insert(0, str(ROOT.parents[1] / "core"))
        import ledger
        import loop_state
        import state_commands
        self.loop_state = loop_state
        self.state_commands = state_commands
        ledger.Ledger.create(self.db).close()
        self._handlers = loop_state.LoopHandlers()
        self._kind = ("single",)
        commands = self.commands()
        commands.publish()
        commands.close()
        rc, out = run_runner("init", "--workspace", self.ws, "--task",
                             self.task, env_extra=self._env())
        self.assertEqual(rc, 0, out)
        self.assertEqual(Path(out["state_dir"]).resolve(),
                         self.sdir.resolve(), out)

    def _restore_env(self, saved):
        if saved is None:
            os.environ.pop("MODEL_PROCTOR_CONTROL_DB", None)
        else:
            os.environ["MODEL_PROCTOR_CONTROL_DB"] = saved

    def commands(self):
        return self.state_commands.StateCommands(
            self.db, self.spool, self.state,
            handlers=self._handlers.mapping(),
            snapshot_parts={"loop": self._handlers.snapshot_part})

    def _env(self):
        return {"MODEL_PROCTOR_CONTROL_DB": str(self.db),
                "BVH_PATH_STATE": str(self.state),
                "BVH_PATH_SPOOL": str(self.spool)}

    def _ticker(self):
        """A governor in miniature: one `take()` per 50 ms, in a thread."""
        stop = threading.Event()
        errors = []

        def run():
            while not stop.is_set():
                commands = self.commands()
                try:
                    answers, named = commands.take()
                    if named:
                        errors.append(named)
                except Exception as exc:            # named, never silent
                    errors.append(repr(exc))
                finally:
                    commands.close()
                time.sleep(0.05)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return stop, thread, errors

    def _rows(self, sql, args=()):
        handle = self.loop_state_ledger()
        try:
            return handle.connection().execute(sql, args).fetchall()
        finally:
            handle.close()

    def loop_state_ledger(self):
        import ledger
        return ledger.Ledger.open(self.db)

    def test_a_dispatch_without_a_governor_refuses_by_name(self):
        env = {"FAKE_WORKER_WRITE": "math_utils.py",
               "FAKE_WORKER_CONTENT": FIXED, **self._env()}
        rc, out = run_runner("dispatch", "--workspace", self.ws,
                             "--task", self.task, "--delegate", str(FAKE_WORKER),
                             env_extra=env)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["error"], "journal_not_applied")
        self.assertIn("governor", out["requires"])
        self.assertEqual(out["journal_state"], "pending", out)
        self.assertFalse((self.sdir / "journal.jsonl").exists(),
                         "store mode wrote a journal.jsonl")
        state = json.loads((self.sdir / "state.json").read_text("utf-8"))
        self.assertEqual(state["dispatches"], [], "a spawn happened unjournaled")
        self.assertEqual((Path(self.ws) / "math_utils.py")
                         .read_text("utf-8"), BUGGY)
        # B13: the closing line for the same dispatch id is in the queue, so the
        # open line is closed when the governor applies both
        requests = [json.loads(p.read_text("utf-8"))
                    for p in self.spool.rglob("req-*.json")]
        opened = [r["payload"]["record"] for r in requests
                  if r["payload"]["record"].get("event") == "dispatch_open"]
        closed = [r["payload"]["record"] for r in requests
                  if r["payload"]["record"].get("event") == "dispatch_finished"]
        self.assertEqual(len(opened), 1, requests)
        self.assertEqual(len(closed), 1, requests)
        self.assertEqual(closed[0].get("status"), "not_started")
        self.assertEqual(opened[0]["dispatch_id"], closed[0]["dispatch_id"])
        commands = self.commands()
        try:
            commands.take()
        finally:
            commands.close()
        rows = self._rows("SELECT event, dispatch_id, payload FROM "
                          "journal_entries WHERE event LIKE 'dispatch%%' "
                          "ORDER BY seq")
        self.assertEqual([row["event"] for row in rows],
                         ["dispatch_open", "dispatch_finished"], rows)
        self.assertEqual(len({row["dispatch_id"] for row in rows}), 1)
        self.assertIn("not_started", rows[-1]["payload"] or "")

    def test_a_stale_board_makes_the_open_set_unreadable(self):
        """Review E (B14): the open set nobody can read is not an empty one."""
        sys.path.insert(0, str(ROOT / "runner"))
        import runner as runner_module
        path = self.state / "snapshot.json"
        path.write_text(json.dumps({"schema": "bvh.snapshot/v1", "tick": 1,
                                    "tick_at": "2020-01-01T00:00:00",
                                    "payload": {"parts": {"loop": {}}}}),
                        encoding="utf-8")
        with self.assertRaises(runner_module.JournalUnreadable) as caught:
            runner_module._journal_open(self.sdir)
        self.assertEqual(caught.exception.state, "stale")
        # and the command names it rather than falling to a traceback
        with self.assertRaises(SystemExit):
            runner_module._refuse(self.sdir, "accept",
                                  {"error": "journal_unreadable",
                                   "journal_state": "stale"})

    def test_a_board_nobody_can_read_refuses_each_command_by_name(self):
        """Review R9: dispatch/status/verify/accept name it as JSON; no sweep."""
        path = self.state / "snapshot.json"
        path.write_text(json.dumps({"schema": "bvh.snapshot/v1", "tick": 1,
                                    "tick_at": "2020-01-01T00:00:00",
                                    "payload": {"parts": {"loop": {}}}}),
                        encoding="utf-8")
        env = self._env()
        rc, out = run_runner("dispatch", "--workspace", self.ws, "--task",
                             self.task, "--delegate", str(FAKE_WORKER),
                             env_extra=env)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["error"], "journal_unreadable")
        self.assertEqual(out["journal_state"], "stale")
        self.assertFalse((self.sdir / "journal.jsonl").exists())
        self.assertEqual(json.loads((self.sdir / "state.json")
                                    .read_text("utf-8"))["dispatches"], [])
        rc, out = run_runner("status", "--workspace", self.ws, env_extra=env)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["journal_state"], "stale")
        rc, out = run_runner("verify", "--workspace", self.ws, "--task",
                             self.task, env_extra=env)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["error"], "journal_unreadable")
        rc, out = run_runner("accept", "--workspace", self.ws, "--task",
                             self.task, env_extra=env)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["error"], "journal_unreadable")
        # the housekeeping call sweeps nothing on an unknown open set
        sys.path.insert(0, str(ROOT / "runner"))
        import runner as runner_module
        sweep = runner_module._sweep_scratch(
            self.sdir, {"task_id": "t1", "dispatches": []}, "nope")
        self.assertEqual(sweep["removed"], [])
        self.assertTrue(str(sweep["errors"][0]).startswith("swept_nothing"),
                        sweep)

    def test_a_named_store_that_is_not_there_refuses_by_name(self):
        env = dict(self._env(),
                   MODEL_PROCTOR_CONTROL_DB=str(self.state / "absent.db"))
        rc, out = run_runner("status", "--workspace", self.ws, env_extra=env)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["error"], "journal_store_unreadable")

    def test_the_journal_lands_in_the_store_and_status_reads_it(self):
        stop, thread, errors = self._ticker()
        try:
            env = {"FAKE_WORKER_WRITE": "math_utils.py",
                   "FAKE_WORKER_CONTENT": FIXED, **self._env()}
            rc, out = run_runner("dispatch", "--workspace", self.ws,
                                 "--task", self.task,
                                 "--delegate", str(FAKE_WORKER), env_extra=env)
        finally:
            stop.set()
            thread.join(timeout=10)
        self.assertEqual(rc, 0, out)
        self.assertEqual(errors, [])
        self.assertFalse((self.sdir / "journal.jsonl").exists())
        commands = self.commands()
        try:
            commands.take()          # one last tick: finished line + snapshot
        finally:
            commands.close()
        rows = self._rows("SELECT event, dispatch_id, envelope_status FROM "
                          "journal_entries WHERE event LIKE 'dispatch%%' "
                          "ORDER BY seq")
        events = [row["event"] for row in rows]
        self.assertEqual(events, ["dispatch_open", "dispatch_finished"], rows)
        self.assertEqual(len({row["dispatch_id"] for row in rows}), 1)
        self.assertEqual(rows[-1]["envelope_status"], "completed")
        self.assertEqual(self._rows("SELECT journal_id FROM journal_entries"
                                    )[0]["journal_id"], str(self.sdir.resolve()))
        self.assertTrue(self._rows(
            "SELECT id FROM events WHERE entity_type='journal'"))
        rc, status = run_runner("status", "--workspace", self.ws,
                                env_extra=self._env())
        self.assertEqual(rc, 0, status)
        self.assertEqual(status["journal_source"], "control.db")
        self.assertEqual(status["journal_state"], "ok")
        self.assertEqual(status["journal_events"], 3)
        self.assertEqual(status["open_journal_ids"], [])
        self.assertEqual(status["journal_tail_corrupt"], False)


if __name__ == "__main__":
    unittest.main()
