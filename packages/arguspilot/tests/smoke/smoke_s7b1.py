#!/usr/bin/env python3
"""smoke_s7b1 — the governor killed, hung and restarted, as a real process.

Lane S7b-1's smoke (plan row S7b, case lane 1: kill, hang, restart, kill during
a write). What it drives is the **shipped** governor as a process of its own:
`<python> -B packages/arguspilot/gov/tick.py --config <config> --once` (or the
loop shape, `--interval`, for the kill at rest) — never `tick.Governor` in this
process. The strict fake host runs as its own server process
(`tests/smoke/host_server.py` over `fake_host.FakeHost`), and the tracker is
`tests/durable_tracker.DurableTracker`, a file, so a comment posted before a
kill is still there after it. Both are chosen through the `fake_host` and
`fake_tracker` config keys of the shipped `fake` family.

Cases, drawn from the seed with `--count`:

* `rest`   — the loop shape completes a tick, then the process is killed while
             it is idle between ticks;
* `tick`   — killed at a random moment inside a tick;
* `remote` — killed inside a page's remote write: the intent is in `control.db`
             and the comment is in the tracker file, the reply is not read;
* `db`     — killed inside a tick that is writing a large spool queue, with the
             store's WAL non-empty at the kill.

After every kill: the definition's command runs again (the restart) and then two
more honest ticks. Then the checks of the row: `PRAGMA integrity_check`, the
ledger chain recomputed, no half-applied CAS row, one comment per intent key in
the tracker, one live host session per lane, and no slot or session lease left
without a live session or an open intent.

`--hang` adds the suspended process: a governor is stopped with
`NtSuspendProcess` inside a slow remote write, longer than its session lease;
a second governor is started meanwhile; the first is resumed. Exactly one of
them writes.

`--clock` steps the governor process's clock (the only clock it reads, through
`datetime.now`) an hour ahead and back between two ticks; the machine's clock is
not changed. `--restart-off` records the task definition with restart disabled
and the dead-man's verdict on the stale heartbeat state (the page itself is
S7b lane 2's).

One line per case, with its measured numbers. Exit 1 when a case fails.

Run: python packages/arguspilot/tests/smoke/smoke_s7b1.py --seed 1 --count 60
"""
import argparse
import ctypes
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_TESTS = _HERE.parent
_PKG = _TESTS.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG / "gov", _PKG, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gov_kit  # noqa: E402
import adapter_doubles  # noqa: E402
import durable_tracker  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import preflight  # noqa: E402
import state_schema  # noqa: E402

TICK = _REPO / "packages" / "arguspilot" / "gov" / "tick.py"
HOST_SERVER = _HERE / "host_server.py"
CLOCK_DIR = _HERE / "late_clock"
LOW_DISK_DIR = _HERE / "low_disk"
LANE = "s7b/lane-a"
KINDS = ("rest", "tick", "remote", "db")
SEAT = {"seats": {"orchestrator": {"model_scoped": False,
                                   "routes": [{"model": "fake/one"}]}}}


# -- the process's own identity -------------------------------------------
def creation_time(pid):
    """A Windows process's creation time (FILETIME ticks), or None."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    try:
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        kernel.GetProcessTimes.argtypes = (
            wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME))
        ok = kernel.GetProcessTimes(handle, ctypes.byref(created),
                                    ctypes.byref(exited),
                                    ctypes.byref(kernel_time),
                                    ctypes.byref(user_time))
        if not ok:
            return None
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def suspend(pid):
    """`NtSuspendProcess` on a process this driver started, checked by pid+time."""
    ntdll = ctypes.WinDLL("ntdll")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x0800 | 0x1000, False, int(pid))
    if not handle:
        raise OSError("OpenProcess failed for %r" % pid)
    try:
        status = ntdll.NtSuspendProcess(handle)
        if status != 0:
            raise OSError("NtSuspendProcess returned %d" % status)
    finally:
        kernel.CloseHandle(handle)


def resume(pid):
    ntdll = ctypes.WinDLL("ntdll")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x0800 | 0x1000, False, int(pid))
    if not handle:
        raise OSError("OpenProcess failed for %r" % pid)
    try:
        status = ntdll.NtResumeProcess(handle)
        if status != 0:
            raise OSError("NtResumeProcess returned %d" % status)
    finally:
        kernel.CloseHandle(handle)


# -- the world of one case -------------------------------------------------
class Case:
    """One temporary root, its host process, its tracker file, its config."""

    def __init__(self, index, kind, seed, machine=False):
        self.index = index
        self.kind = kind
        self.seed = seed
        self.roots = gov_kit.Roots()
        self.tmp = self.roots.tmp
        self.db = Path(self.roots.db)
        self.tracker_path = self.tmp / "tracker.json"
        self.host_dir = self.tmp / "host"
        self.host_dir.mkdir(parents=True, exist_ok=True)
        self.host_proc = None
        self.host = None
        self.lock_file = self.tmp / "versions.lock.json"
        self.config_path = Path(self.roots.gov) / "config.json"
        self.lane = "%s-%d" % (LANE, index)
        self.faults = []
        # the kit's machine (a runner with no Kimi has no seat at all): written
        # only when the caller asks for it; the long command keeps this machine's
        if machine:
            gov_kit.machine_env(self.tmp)
        self.tracker = durable_tracker.JsonTracker(self.tracker_path)
        self.roots.migrated_store().close()
        gov_kit.seed_plans(str(self.db), self.tracker, [self.target()])
        self._write_lock()

    def _write_lock(self):
        if (self.tmp / "machine").is_dir():
            _path, observed = gov_kit.machine_lock(
                self.tmp, environment=child_env(self.tmp), lock=self.lock_file)
        else:
            observed = preflight.observe_all()
            components = {}
            licences = {"kimi_code": "proprietary", "superpowers": "MIT",
                        "gitleaks": "MIT", "python": "PSF-2.0"}
            for name in preflight.REQUIRED:
                seen = observed.get(name) or {}
                components[name] = {"version": str(seen.get("version") or "0"),
                                    "licence": licences.get(name, "unknown"),
                                    "sha256": None}
            self.lock_file.write_text(json.dumps(
                {"schema": "bvh.versions/v1", "components": components},
                indent=1, sort_keys=True), encoding="utf-8")
        self.observed_problems = preflight.check(
            json.loads(self.lock_file.read_text(encoding="utf-8")), observed)

    # -- the host ----------------------------------------------------------
    def start_host(self):
        self.host_proc = subprocess.Popen(
            [sys.executable, "-B", str(HOST_SERVER),
             "--instances", str(self.host_dir),
             "--server-id", "srv-%d" % self.index],
            env=child_env(self.tmp), cwd=str(self.tmp),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            stderr=subprocess.PIPE)
        ready = json.loads(self.host_proc.stdout.readline())
        if not ready.get("ready"):
            raise RuntimeError("the host did not start: %r" % (ready,))
        self.host = ready
        return ready

    def ask(self, body):
        """One control call on the host's stdin; one JSON answer on its stdout."""
        self.host_proc.stdin.write(json.dumps(body) + "\n")
        self.host_proc.stdin.flush()
        return json.loads(self.host_proc.stdout.readline())

    def host_state(self):
        return self.ask({"call": "state"}).get("sessions") or {}

    def stop_host(self):
        if self.host_proc is None:
            return
        try:
            self.ask({"call": "stop"})
        except (OSError, ValueError):
            pass
        try:
            self.host_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.host_proc.kill()
            self.host_proc.wait(timeout=10)
        _close(self.host_proc)
        self.host_proc = None

    # -- the configuration -------------------------------------------------
    def config(self, reply_delay=0.0):
        # a start places its lane's folder from a real clone (Q13): the kit's
        # one helper makes it, and the doubled host answers its HEAD as the base
        checkout, _sha = self.roots.checkout()
        targets = [self.target()]
        body = self.roots.config(
            targets=targets, roster=["fake/one"], lock=str(self.lock_file),
            seats=SEAT, host_ttl_seconds=5,
            fake_host=str(self.host_dir),
            fake_tracker=str(self.tracker_path),
            repo_checkout=str(checkout),
            project=gov_kit.project_for_board(targets, prefix="PROJ"))
        body["page_ticket"] = adapter_doubles.TICKET
        delay = durable_tracker.delay_path(self.tracker_path)
        if reply_delay:
            delay.write_text(json.dumps({"seconds": float(reply_delay)}),
                             encoding="utf-8")
        elif delay.exists():
            delay.unlink()
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        return body

    def target(self, **over):
        row = dict(gov_kit.TARGET)
        row.update({"key": "t-%d" % self.index, "lane": self.lane})
        row.update(over)
        return row

    # -- the tracker -------------------------------------------------------
    def tracker_lines(self):
        return self.tracker.all_rows()

    # -- the store ---------------------------------------------------------
    def rows(self, sql, args=()):
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def tick_count(self):
        rows = self.rows("SELECT COUNT(*) AS n FROM events WHERE "
                         "entity_type='tick'")
        return int(rows[0]["n"]) if rows else 0


# -- running the definition's command --------------------------------------
def child_env(tmp, clock_offset=None, extra=()):
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PYTHON")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TEMP"] = str(tmp)
    env["TMP"] = str(tmp)
    # the case's own worktree root: a case that reuses a lane name must not find
    # another case's (or a killed run's) folder standing in the machine's root
    env["BVH_PATH_WT"] = str(Path(tmp) / "wt")
    # the kit's machine, when the case wrote one: its paths are what the
    # preflight's observers read in the child (a runner has none of them)
    if (Path(tmp) / "machine").is_dir():
        env.update(gov_kit.machine_env(tmp, write=False))
    env.pop("PYTHONPYCACHEPREFIX", None)
    parts = [str(p) for p in extra if p] + [str(LOW_DISK_DIR)] + \
        [one for one in (os.environ.get("PYTHONPATH") or "").split(os.pathsep)
         if one]
    if parts:
        env["PYTHONPATH"] = os.pathsep.join(parts)
    if clock_offset:
        env["BVH_SMOKE_CLOCK_OFFSET_S"] = str(clock_offset)
    return env


def command(config_path, once=True):
    """The governor's own start, as shipped: `py_start`'s flags, then the tick."""
    import py_start
    return py_start.start(sys.executable, TICK,
                          ["--config", str(config_path)]
                          + (["--once"] if once else
                             ["--interval", "3600"]))


def run(config_path, tmp, timeout=180, clock_offset=None, extra=()):
    started = time.perf_counter()
    proc = subprocess.run(command(config_path), env=child_env(
        tmp, clock_offset, extra), cwd=str(tmp), capture_output=True, text=True,
        timeout=timeout)
    return {"rc": proc.returncode, "out": proc.stdout, "err": proc.stderr,
            "seconds": round(time.perf_counter() - started, 3),
            "report": _last_json(proc.stdout)}


def spawn(config_path, tmp, once=True, clock_offset=None, extra=()):
    proc = subprocess.Popen(command(config_path, once), env=child_env(
        tmp, clock_offset, extra), cwd=str(tmp), stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True)
    proc.created_at = creation_time(proc.pid)
    # The report is one JSON line, and a line larger than the pipe's buffer
    # blocks the child's write for ever if nobody reads it: the pipes are
    # drained by their own threads, as `subprocess.run` does.
    proc.out_lines, proc.err_lines = [], []
    for stream, sink in ((proc.stdout, proc.out_lines),
                         (proc.stderr, proc.err_lines)):
        threading.Thread(target=_drain, args=(stream, sink),
                         daemon=True).start()
    return proc


def _drain(stream, sink):
    try:
        for line in stream:
            sink.append(line)
    except (OSError, ValueError):
        pass


def _last_json(text):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            body = json.loads(line)
        except ValueError:
            continue
        if isinstance(body, dict):
            return body
    return None


def kill(proc, delay):
    """Kill a process this driver started, after `delay`; its pid+time recorded."""
    time.sleep(max(0.0, delay))
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=30)
    _close(proc)
    return {"pid": proc.pid, "created_at": getattr(proc, "created_at", None),
            "rc": proc.returncode}


def _close(proc):
    """Close the pipes of a spawned process; a warning here would be the driver's."""
    for name in ("stdout", "stderr"):
        stream = getattr(proc, name, None)
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def wait_for(predicate, timeout, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


# -- the checks ------------------------------------------------------------
def check(case, expect_pages=0):
    """The row's checks after the restart and its two honest ticks."""
    faults = []
    measured = {}
    conn = state_schema.open_control(str(case.db))
    try:
        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        measured["integrity"] = "ok" if integrity == ["ok"] else integrity[:3]
        if measured["integrity"] != "ok":
            faults.append(("integrity", integrity[:3]))
        ledger = ledger_module.Ledger(conn=conn)
        try:
            ledger.verify_chain(conn)
            measured["chain"] = "ok"
        except Exception as exc:               # noqa: BLE001 - the fault itself
            measured["chain"] = "%s: %s" % (type(exc).__name__, str(exc)[:160])
            faults.append(("chain", measured["chain"]))
        cas = conn.execute(
            "SELECT COUNT(*) FROM events WHERE revision_after IS NOT NULL AND "
            "revision_before IS NOT NULL AND revision_after NOT IN "
            "(revision_before, revision_before + 1)").fetchone()[0]
        duplicate = conn.execute(
            "SELECT COUNT(*) FROM (SELECT entity_type, entity_id, revision_after "
            "FROM events WHERE revision_after IS NOT NULL GROUP BY entity_type, "
            "entity_id, revision_after HAVING COUNT(*) > 1)").fetchone()[0]
        measured["cas"] = {"inconsistent": int(cas), "duplicate": int(duplicate)}
        if cas or duplicate:
            faults.append(("cas", measured["cas"]))
        intents = [dict(row) for row in conn.execute(
            "SELECT intent_id, key, state FROM remote_write_intents")]
        measured["intents"] = {}
        for one in intents:
            measured["intents"][one["state"]] = \
                measured["intents"].get(one["state"], 0) + 1
        open_now = [one for one in intents
                    if one["state"] in ("INTENDED", "WRITTEN",
                                        "OUTCOME_UNKNOWN")]
        # one comment per key, and every intent's key has at most one
        lines = case.tracker_lines()
        by_key = {}
        for line in lines:
            key = line.get("key")
            by_key[key] = by_key.get(key, 0) + 1
        measured["comments"] = len(lines)
        measured["keys"] = len(by_key)
        second = {key: count for key, count in by_key.items() if count > 1}
        if second:
            faults.append(("a second write for one key", second))
        # one live session per lane
        sessions = case.host_state()
        by_lane = {}
        for sid, one in sessions.items():
            meta = one.get("metadata") or {}
            lane = meta.get("bvh_lane") or meta.get("lane") or one.get("title")
            by_lane.setdefault(lane, []).append(sid)
        measured["host_sessions"] = sum(len(v) for v in by_lane.values())
        measured["lane_sessions"] = by_lane.get(case.lane, [])
        if len(measured["lane_sessions"]) > 1:
            faults.append(("one live session per lane", by_lane[case.lane]))
        rows = [dict(row) for row in conn.execute(
            "SELECT sid, state FROM sessions WHERE lane=?", (case.lane,))]
        measured["ledger_sessions"] = rows
        if len(rows) > 1:
            faults.append(("more than one session row for the lane", rows))
        # no orphan lease or slot
        slots = [dict(row) for row in conn.execute(
            "SELECT id, lane, session_id, lease_id FROM slot_leases "
            "WHERE state='held'")]
        leases = [dict(row) for row in conn.execute(
            "SELECT id, kind, scope, owner_id FROM leases WHERE state='held'")]
        live = set(sessions)
        latest = {}
        for row in conn.execute(
                "SELECT entity_id, payload FROM events WHERE "
                "entity_type='start_intent' ORDER BY seq"):
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            latest[row["entity_id"]] = body.get("state")
        open_start = [lane for lane, state in latest.items()
                      if state in ("open", "unknown")]
        measured["slots"], measured["leases"] = len(slots), len(leases)
        measured["open_starts"] = len(open_start)
        for slot in slots:
            if slot["session_id"] in live:
                continue
            if slot["lane"] in open_start:
                continue
            faults.append(("a slot with no live session", slot))
        for lease in leases:
            if lease["kind"] != "session":
                continue
            mine = [one for one in slots if one["lease_id"] == lease["id"]]
            if mine:
                continue
            faults.append(("a session lease with nothing behind it", lease))
        # pages: the governor wrote none by itself for a kill
        page_events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='page'").fetchone()[0]
        # (the seat's own page about this machine's components is not one: a
        # runner without the host app refuses the start and says so once)
        page_comments = [line for line in lines
                         if "bvh:page:" in str(line.get("body") or "")
                         and "bvh:page:host_" not in str(line.get("body") or "")]
        measured["pages"] = {"events": int(page_events),
                             "comments": len(page_comments)}
        if expect_pages is not None and len(page_comments) > expect_pages:
            faults.append(("a page the case did not ask for",
                           len(page_comments)))
        open_intents = conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents WHERE state IN "
            "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')").fetchone()[0]
        measured["open_intents"] = int(open_intents)
        # a remote-write lease outliving a killed owner is STO-2's holder rule:
        # measured, with the owner's process state, not counted as an orphan
        writers = []
        for lease in leases:
            if lease["kind"] != "remote_write":
                continue
            pid = None
            for part in str(lease["owner_id"]).split("/"):
                if part.isdigit():
                    pid = int(part)
                    break
            writers.append({"id": lease["id"], "owner": lease["owner_id"],
                            "owner_pid": pid,
                            "owner_alive": None if pid is None
                            else creation_time(pid) is not None})
        measured["remote_write_leases"] = writers
    finally:
        conn.close()
    return measured, faults


def heartbeat_state(case, offset_s=0.0):
    """What the dead-man reads at the state root, and its verdict there."""
    import deadman
    record, status = deadman.read_heartbeat(deadman.heartbeat_path(
        case.roots.state))
    now = time.time() + offset_s
    decision = deadman.decide(record, status, now)
    return {"status": status, "record": record, "decision": decision}


# -- one case --------------------------------------------------------------
def run_case(index, kind, seed, args):
    case = Case(index, kind, seed, machine=getattr(args, "machine", False))
    rng = random.Random("%s-%s" % (seed, index))
    started = time.perf_counter()
    try:
        case.start_host()
        case.config()
        runs = [run(case.config_path, case.tmp)
                for _ in range(max(1, int(getattr(args, "warm", 2))))]
        first = runs[0]
        base = {"rcs": [one["rc"] for one in runs],
                "warm_s": round(first["seconds"], 3)}
        if any(one["rc"] != 0 for one in runs):
            case.faults.append(("the warm-up ticks did not complete", runs))
        sessions = case.host_state()
        base["started_lane"] = len(sessions)
        base["observed_problems"] = list(case.observed_problems)
        base["free_bytes"] = (((first.get("report") or {}).get("cap") or {})
                              .get("reading") or {}).get("free_bytes")
        warm = max(0.2, float(first["seconds"]))
        delay = 0.0
        kill_note = {}
        if kind == "rest":
            # the loop shape: one completed tick, then the process rests
            before = case.tick_count()
            proc = spawn(case.config_path, case.tmp, once=False)
            if not wait_for(lambda: case.tick_count() > before, 120):
                case.faults.append(("the rest tick never completed", None))
            kill_note = kill(proc, rng.uniform(0.0, 0.05))
        elif kind == "tick":
            delay = rng.uniform(0.05, max(0.08, warm * 0.9))
            proc = spawn(case.config_path, case.tmp)
            kill_note = kill(proc, delay)
            if kill_note["rc"] == 0:
                # it finished before the kill: a second, shorter draw
                delay = rng.uniform(0.02, max(0.05, warm * 0.4))
                proc = spawn(case.config_path, case.tmp)
                kill_note = kill(proc, delay)
                kill_note["retried"] = True
            kill_note["wal_at_kill"] = _wal(case.db)["bytes"]
        elif kind == "remote":
            # a release file changes: the next tick opens a condition and pages
            changed = Path(case.roots.release) / "gov" / "tick.py"
            changed.write_text("changed by case %d\n" % index, encoding="utf-8")
            case.config(reply_delay=args.reply_delay)
            before = len(case.tracker_lines())
            proc = spawn(case.config_path, case.tmp)
            landed = wait_for(lambda: len(case.tracker_lines()) > before,
                              max(30.0, args.reply_delay + 20))
            kill_note = kill(proc, 0.0)
            kill_note["comment_landed"] = landed
            if not landed:
                case.faults.append(("the page's comment never landed", None))
            kill_note["wal_at_kill"] = _wal(case.db)["bytes"]
        else:                                   # db
            kill_note = {}
            wal_path = Path(str(case.db) + "-wal")
            for attempt in range(3):
                _queue(case, 120, "a%d" % attempt)
                proc = spawn(case.config_path, case.tmp)
                # the kill waits for this tick's first write: the WAL appears,
                # then the process dies inside the writing tick
                wrote = wait_for(
                    lambda: wal_path.exists() and wal_path.stat().st_size > 0,
                    30.0, 0.01)
                delay = rng.uniform(0.0, 0.05) if wrote else rng.uniform(0.4, 2.6)
                kill_note = kill(proc, delay)
                probe = _wal(case.db)
                kill_note.update({"wal_at_kill": probe["bytes"],
                                  "wal_exists": probe["exists"],
                                  "wal_waited": wrote, "attempt": attempt + 1,
                                  "delay": round(delay, 3)})
                if probe["bytes"] > 0:
                    break
            if kill_note.get("wal_at_kill", 0) <= 0:
                case.faults.append(("the db kill found no open write", kill_note))
        base["kill"] = kill_note
        # the restart and the honest ticks after it
        restarts = [run(case.config_path, case.tmp)
                    for _ in range(max(1, int(getattr(args, "restarts", 3))))]
        base["rcs"] += [one["rc"] for one in restarts]
        base["restart_s"] = [one["seconds"] for one in restarts]
        if any(one["rc"] != 0 for one in restarts):
            case.faults.append(("a restart tick did not complete", restarts))
        measured, faults = check(case, expect_pages=1 if kind == "remote" else 0)
        measured.update(base)
        measured["heartbeat"] = "fresh" if heartbeat_state(
            case)["decision"].get("page") is None else \
            heartbeat_state(case)["decision"].get("page")
        case.faults.extend(faults)
        # case (c): a restart after a kill needs no page
        if kind in ("rest", "tick") and measured["pages"]["comments"]:
            case.faults.append(("a kill produced a page", measured["pages"]))
        measured["seconds"] = round(time.perf_counter() - started, 2)
        return case, measured
    finally:
        try:
            case.stop_host()
        finally:
            if not args.keep:
                case.roots.close()


def _wal(db):
    """The store's write-ahead log at the instant of a kill: bytes, and present."""
    bytes_seen = 0
    exists = False
    for name in ("%s-wal" % db, "%s-journal" % db):
        path = Path(name)
        if path.exists():
            exists = True
            bytes_seen = max(bytes_seen, path.stat().st_size)
    return {"bytes": bytes_seen, "exists": exists}


def _queue(case, count, tag="a0"):
    import state_service
    for number in range(count):
        request = ifc.StateRequest(
            request_id="req-%d-%s-%d" % (case.index, tag, number),
            sid="sess-%d" % case.index, verb="reconcile",
            register_revision=0,
            payload={"ticket_key": adapter_doubles.TICKET})
        state_service.write_request(Path(case.roots.spool), request)


# -- the hang: one suspended governor, one second governor ------------------
# -- the remote-write kinds a tick writes, measured or named ----------------
#: The kinds a governor *tick* writes (the stages that call the writer). Only the
#: ones this process world can be made to write are measured here; a kind whose
#: stage needs a world fact the scripted smoke has not got is named with the
#: fact, and a kind no tick writes at all is named with its owner.
TICK_WRITE_KINDS = ("page", "comment", "field_write", "approval",
                    "status_write")
#: What this world writes, per kind, and why (None: named, not simulated).
MEASURED = {"page": "a release change: the tick's own page path"}
NOT_REACHED_HERE = {
    "comment": "the done ask is written when a landed run has its receipt; the "
               "scripted lane never lands, so no tick here reaches it",
    "field_write": "the closure record is written for a landed run; the scripted "
                   "lane never lands",
    "approval": "the kill is shown on the file-backed double "
                "(`test_e2eb_writer_kills`): one `governor-bar` check, one row, "
                "and the row can never end CONFIRMED -- `_approval_found` states "
                "no content hash and the writer confirms only on one; the repair "
                "is the lead's to rule",
    "status_write": "a tick's status write is the bar's findings check, on the "
                    "same stage as `approval`; the file-backed world writes no "
                    "findings check (the bar's decide answers no finding here)",
}
#: Kinds of the writer's table no tick writes: each one's owner is named.
NO_TICK_KIND = {
    "push": "the train's own push (MRG-3's accepted exception), not a tick",
    "pr_open": "the train opens the batch PR, not a tick",
    "pr_merge": "the train merges a batch, not a tick",
    "plan_publish": "the planner publishes a plan (PLN-3), not this tick's stage",
    "prompt": "a prompt belongs to the session host, not to a tracker write of "
              "the tick",
    "anchor_post": "the anchor has its own command; no stage of the tick posts it",
    "custody_export": "the custody export runs when a session ends, not from a "
                      "tick",
}


def kill_kind(kind, args):
    """One remote-write kind, killed as a governor *process*: measured or named.

    `page` is measured with the `remote` case (the process killed after the
    comment lands and before its reply is read; the restart settles the key by
    the one lookup, leaving one object and one completed row). Every other kind
    of the tick's five is named with the world fact this smoke has not got, and
    every kind no tick writes is named with its owner — never simulated.
    """
    if kind in MEASURED:
        case, measured = run_case(1, "remote", args.seed, args)
        return dict(measured, kind=kind, state="measured",
                    how=MEASURED[kind], faults=list(case.faults))
    if kind in NOT_REACHED_HERE:
        return {"kind": kind, "state": "named", "why": NOT_REACHED_HERE[kind]}
    if kind in NO_TICK_KIND:
        return {"kind": kind, "state": "no_tick", "why": NO_TICK_KIND[kind]}
    raise LookupError("%r is not in the writer's table this leg covers" % (kind,))


def run_hang(args):
    case = Case(9000, "hang", args.seed, machine=getattr(args, "machine", False))
    measured = {"kind": "hang"}
    faults = []
    try:
        case.start_host()
        case.config()
        run(case.config_path, case.tmp)
        run(case.config_path, case.tmp)
        sessions = case.host_state()
        measured["started_lane"] = len(sessions)
        # a slow page write: the process is inside the tracker's reply delay
        changed = Path(case.roots.release) / "gov" / "tick.py"
        changed.write_text("changed by the hang case\n", encoding="utf-8")
        case.config(reply_delay=args.reply_delay)
        lease_rows = case.rows("SELECT id, kind, scope, ends_at FROM leases "
                               "WHERE state='held' AND kind='session'")
        before_ticks = case.tick_count()
        before_comments = len(case.tracker_lines())
        proc = spawn(case.config_path, case.tmp)
        if not wait_for(lambda: len(case.tracker_lines()) > before_comments,
                        max(30.0, args.reply_delay + 20)):
            faults.append(("the hung tick never wrote its comment", None))
        suspended_at = time.time()
        # the comment is written and the reply is not read: the window opened
        comments_at_suspend = len(case.tracker_lines())
        suspend(proc.pid)
        # longer than the lease the governor took (host_ttl_seconds = 5)
        lease_end = lease_rows[0]["ends_at"] if lease_rows else None
        while time.time() - suspended_at < 8:
            time.sleep(0.1)
        import clock as clock_module
        now_at_second = clock_module.now()
        # a second governor meanwhile: the same root, the definition's command
        second = run(case.config_path, case.tmp, timeout=120)
        measured["second"] = {"rc": second["rc"],
                              "refused": (second["report"] or {}).get("code"),
                              "seconds": second["seconds"]}
        measured["lease_end"] = lease_end
        measured["now_at_second"] = now_at_second
        measured["lease_expired_at_the_second"] = bool(
            lease_end and lease_end < now_at_second)
        measured["ticks_after_second"] = case.tick_count() - before_ticks
        measured["comments_after_second"] = len(case.tracker_lines()) - \
            comments_at_suspend
        # the first wakes: it finishes its one tick and exits
        resume(proc.pid)
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            faults.append(("the resumed governor did not finish", None))
        _close(proc)
        measured["first"] = {"rc": proc.returncode,
                            "created_at": getattr(proc, "created_at", None),
                            "pid": proc.pid}
        measured["ticks_after_resume"] = case.tick_count() - before_ticks - \
            measured["ticks_after_second"]
        # exactly one of them wrote: one tick record and one comment for the key
        if measured["second"]["rc"] == 0:
            faults.append(("the second governor started", measured["second"]))
        if measured["ticks_after_second"] != 0:
            faults.append(("the second governor wrote a tick",
                           measured["ticks_after_second"]))
        if measured["comments_after_second"] != 0:
            faults.append(("the second governor wrote a comment",
                           measured["comments_after_second"]))
        if measured["ticks_after_resume"] != 1:
            faults.append(("the resumed governor's one tick",
                           measured["ticks_after_resume"]))
        after, more = check(case, expect_pages=1)
        measured.update(after)
        faults.extend(more)
        by_key = {}
        for line in case.tracker_lines():
            by_key[line.get("key")] = by_key.get(line.get("key"), 0) + 1
        measured["comments_per_key"] = by_key
        if any(count > 1 for count in by_key.values()):
            faults.append(("a second write for one key", by_key))
        return measured, faults
    finally:
        try:
            case.stop_host()
        finally:
            if not args.keep:
                case.roots.close()


def _stamp_now():
    import clock
    return clock.now()


def run_remote_settle(args):
    """A kill mid-remote-write, then the settle: one comment, one confirmed key.

    The killed process's remote-write lease is held until its TTL (STO-2's
    holder rule, 60 s), so this case waits it out and then shows the next tick
    settling the open intent by lookup — never a second comment for the key.
    """
    case = Case(9300, "remote_settle", args.seed, machine=getattr(args, "machine", False))
    measured = {"kind": "remote_settle"}
    faults = []
    try:
        case.start_host()
        case.config()
        run(case.config_path, case.tmp)
        run(case.config_path, case.tmp)
        changed = Path(case.roots.release) / "gov" / "tick.py"
        changed.write_text("changed by the settle case\n", encoding="utf-8")
        case.config(reply_delay=args.reply_delay)
        before = len(case.tracker_lines())
        proc = spawn(case.config_path, case.tmp)
        landed = wait_for(lambda: len(case.tracker_lines()) > before,
                          max(30.0, args.reply_delay + 20))
        kill(proc, 0.0)
        measured["comment_landed"] = landed
        rows = case.rows("SELECT id, owner_id, ends_at FROM leases WHERE "
                         "state='held' AND kind='remote_write'")
        measured["lease"] = rows
        refused = run(case.config_path, case.tmp)
        measured["while_held"] = {"rc": refused["rc"],
                                  "page": ((refused["report"] or {}).get(
                                      "report") or {}).get("pages")}
        if rows:
            import datetime as _dt
            ends = _dt.datetime.strptime(rows[0]["ends_at"],
                                         "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=_dt.timezone.utc).timestamp()
            while time.time() < ends + 2:
                time.sleep(1.0)
            measured["waited_s"] = round(time.time() - (ends - 60), 1)
        settled = run(case.config_path, case.tmp)
        again = run(case.config_path, case.tmp)
        measured["rcs"] = [refused["rc"], settled["rc"], again["rc"]]
        result, more = check(case, expect_pages=1)
        measured.update(result)
        faults.extend(more)
        intents = case.rows("SELECT intent_id, key, state FROM "
                            "remote_write_intents")
        measured["intent_states"] = sorted({row["state"] for row in intents})
        if measured["intent_states"] != ["CONFIRMED"]:
            faults.append(("the intent did not settle", intents))
        counts = {}
        for line in case.tracker_lines():
            counts[line.get("key")] = counts.get(line.get("key"), 0) + 1
        measured["comments_per_key"] = counts
        if any(count != 1 for count in counts.values()):
            faults.append(("not one comment per key", counts))
        return measured, faults
    finally:
        try:
            case.stop_host()
        finally:
            if not args.keep:
                case.roots.close()


# -- the clock: an hour ahead and back between two ticks -------------------
def run_clock(args):
    case = Case(9100, "clock", args.seed, machine=getattr(args, "machine", False))
    measured = {"kind": "clock"}
    faults = []
    try:
        case.start_host()
        case.config()
        first = run(case.config_path, case.tmp)
        ticks_before = case.tick_count()
        ahead = run(case.config_path, case.tmp, clock_offset=3600,
                    extra=[CLOCK_DIR])
        ahead_ticks = case.tick_count()
        after_ahead = heartbeat_state(case)
        back = run(case.config_path, case.tmp)
        after_back = heartbeat_state(case)
        after = run(case.config_path, case.tmp)
        measured.update({"rcs": [first["rc"], ahead["rc"], back["rc"],
                                 after["rc"]],
                         "ticks": [ticks_before, ahead_ticks,
                                   case.tick_count()],
                         "ahead": {"status": after_ahead["status"],
                                   "page": after_ahead["decision"].get("page"),
                                   "why": after_ahead["decision"].get("why"),
                                   "epoch": (after_ahead["record"] or {}).get(
                                       "epoch")},
                         "back": {"status": after_back["status"],
                                  "page": after_back["decision"].get("page"),
                                  "why": after_back["decision"].get("why")}})
        state = heartbeat_state(case)
        measured["heartbeat"] = {"status": state["status"],
                                "page": state["decision"].get("page"),
                                "why": state["decision"].get("why")}
        after_state = heartbeat_state(case, offset_s=0.0)
        measured["deadman_now"] = after_state["decision"].get("page")
        if any(one["rc"] != 0 for one in (first, ahead, back, after)):
            faults.append(("a tick across the clock jump did not complete",
                           measured["rcs"]))
        # A forward step makes a running lane's host progress stamp look an hour
        # old, and the missed-progress rule reads that honestly: one page is the
        # rule's answer, not a fault. What must hold is one comment per key (the
        # check's own rule) and the store's integrity.
        result, more = check(case, expect_pages=None)
        measured.update(result)
        faults.extend(more)
        measured["comments"] = len(case.tracker_lines())
        counts = {}
        for line in case.tracker_lines():
            counts[line.get("key")] = counts.get(line.get("key"), 0) + 1
        if any(count > 1 for count in counts.values()):
            faults.append(("a clock jump wrote one key twice", counts))
        return measured, faults
    finally:
        try:
            case.stop_host()
        finally:
            if not args.keep:
                case.roots.close()


# -- the task definition: restart disabled ---------------------------------
def run_restart_off(args):
    """The definition's restart setting, and the state a kill leaves behind."""
    import install_release
    import deadman
    measured = {"kind": "restart_off"}
    faults = []
    folder = Path(tempfile.mkdtemp(prefix="s7b1-release-"))
    try:
        (folder / "runtime").mkdir()
        (folder / "runtime" / "python.exe").write_text("", encoding="utf-8")
        (folder / "packages" / "arguspilot" / "gov").mkdir(parents=True)
        (folder / "packages" / "arguspilot" / "gov" / "tick.py").write_text(
            "", encoding="utf-8")
        (folder / "config.json").write_text("{}", encoding="utf-8")
        on = install_release.task_definition(folder)
        off = install_release.task_definition(folder, count=0)
        measured["restart_on"] = on["settings"]["restart_on_failure"]
        measured["restart_off"] = off["settings"]["restart_on_failure"]
        measured["multiple_instances"] = off["settings"]["multiple_instances"]
        if off["settings"]["restart_on_failure"]["count"] != 0:
            faults.append(("restart disabled is not in the definition", off))
    finally:
        shutil.rmtree(str(folder), ignore_errors=True)
    # the state after a kill with no restart: the heartbeat goes stale
    case = Case(9200, "restart_off", args.seed, machine=getattr(args, "machine", False))
    try:
        case.start_host()
        case.config()
        run(case.config_path, case.tmp)
        fresh = heartbeat_state(case)
        stale = heartbeat_state(case, offset_s=deadman.STALE_AFTER_S + 60)
        measured["state_fresh"] = fresh["decision"].get("page")
        measured["state_stale"] = {"page": stale["decision"].get("page"),
                                   "silent_s": stale["decision"].get("silent_s")}
        if fresh["status"] != "ok":
            faults.append(("no heartbeat after a completed tick",
                           fresh["status"]))
        if stale["decision"].get("page") != deadman.PAGE_STALE:
            faults.append(("a stale heartbeat does not show the page state",
                           stale["decision"]))
    finally:
        try:
            case.stop_host()
        finally:
            if not args.keep:
                case.roots.close()
    return measured, faults


# -- the run ---------------------------------------------------------------
def draw(count, seed):
    """A seeded order with every kind present as evenly as `count` allows."""
    drawn = random.Random(seed)
    order = [KINDS[index % len(KINDS)] for index in range(count)]
    drawn.shuffle(order)
    return order


def main(argv=None):
    parser = argparse.ArgumentParser(prog="smoke_s7b1")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--count", type=int, default=60)
    parser.add_argument("--reply-delay", type=float, default=5.0)
    parser.add_argument("--keep", action="store_true",
                        help="keep each case's root (a failure to look at)")
    parser.add_argument("--no-hang", action="store_true")
    parser.add_argument("--no-clock", action="store_true")
    parser.add_argument("--no-restart-off", action="store_true")
    parser.add_argument("--no-remote-settle", action="store_true")
    args = parser.parse_args(argv)
    failures, seconds = 0, time.perf_counter()
    windows = {"db_wal": 0, "db_cases": 0, "remote_landed": 0,
               "remote_cases": 0}
    for index, kind in enumerate(draw(args.count, args.seed)):
        case, measured = run_case(index, kind, args.seed, args)
        verdict = "PASS" if not case.faults else "FAIL"
        if case.faults:
            failures += 1
        killed = measured.get("kill") or {}
        if kind == "db":
            windows["db_cases"] += 1
            windows["db_wal"] += 1 if killed.get("wal_at_kill") else 0
        if kind == "remote":
            windows["remote_cases"] += 1
            windows["remote_landed"] += 1 if killed.get("comment_landed") else 0
        print("case %03d %-6s %s wal_at_kill=%s started=%s %s%s"
              % (index, kind, " ".join("%s=%s" % (key, measured.get(key))
                                       for key in ("rcs", "integrity", "chain",
                                                   "cas", "comments", "keys",
                                                   "host_sessions", "slots",
                                                   "leases", "open_intents",
                                                   "heartbeat", "seconds")),
                 killed.get("wal_at_kill"), measured.get("started_lane"),
                 verdict,
                 "" if not case.faults else " faults=%r" % (case.faults[:3],)),
              flush=True)
    for extra in ([] if args.no_hang else ["hang"],
                  [] if args.no_clock else ["clock"],
                  [] if args.no_restart_off else ["restart_off"],
                  [] if args.no_remote_settle else ["remote_settle"]):
        if extra:
            measured, faults = {"hang": run_hang, "clock": run_clock,
                                "restart_off": run_restart_off,
                                "remote_settle": run_remote_settle}[
                                    extra[0]](args)
            verdict = "PASS" if not faults else "FAIL"
            if faults:
                failures += 1
            print("%-11s %s %s%s" % (extra[0], json.dumps(
                measured, default=str, sort_keys=True), verdict,
                "" if not faults else " faults=%r" % (faults[:3],)), flush=True)
    spent = round(time.perf_counter() - seconds, 1)
    print("windows %s" % json.dumps(windows, sort_keys=True))
    print("summary cases=%d failures=%d seconds=%s seed=%d"
          % (args.count, failures, spent, args.seed))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
