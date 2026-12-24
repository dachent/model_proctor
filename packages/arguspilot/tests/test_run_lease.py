"""P08: the shipped launcher — gate, lease, brief, child, release (STO-2).

Every run here is a real process the test starts, on a real `control.db` in a
temp folder, with the lock's readings supplied as a fixture (this machine has no
pinned toolset). Nothing reaches the network or the harness state folder.
"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import interfaces as ifc  # noqa: E402
import launch_gate  # noqa: E402
import lease_store  # noqa: E402
import run_lease  # noqa: E402

CHILD = Path(__file__).resolve().parent / "fixtures" / "run_lease" / "child.py"
LAUNCH_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "launch"
LOCK_FILE = REPO_ROOT / "versions.lock.json"


def readings():
    """Readings that match the repository's own lock, so the gate passes hermetically."""
    lock = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
    return {name: {"version": entry["version"], "sha256": entry.get("sha256")}
            for name, entry in lock["components"].items()}


OBSERVED = readings()


def _temp(prefix):
    """A temp folder whose cleanup cannot fail the verdict already reached.

    A launcher's child log stays open a moment after the process ends on Windows;
    that is a cleanup race, not a test result.
    """
    return tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)


def wait_for(path, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path(path).exists():
            return True
        time.sleep(0.02)
    return False


def dead(pid):
    return ifc.process_creation_time(pid) is None


class Harness:
    """One temp tree, one temp store, and the child's argv."""

    def __init__(self, root):
        self.root = Path(root)
        self.tree = self.root / "tree"
        self.tree.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "control.db"

    def child(self, marker="marker.json", wait=None, exit_code=0):
        argv = [sys.executable, str(CHILD), "--db", str(self.db),
                "--lib", str(REPO_ROOT / "core"),
                "--marker", str(self.tree / marker), "--exit", str(exit_code)]
        if wait is not None:
            argv += ["--wait", str(wait)]
        return argv

    def observed(self):
        """A readings file that matches this repository's lock, for the CLI runs."""
        path = self.root / "observed.json"
        if not path.exists():
            path.write_text(json.dumps(OBSERVED), encoding="utf-8")
        return path

    def marker(self, name="marker.json"):
        path = self.tree / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def store(self):
        return lease_store.LeaseStore(self.db)

    def cli(self, args, cwd=None):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        return subprocess.Popen([sys.executable, str(PKG / "run_lease.py"), *args],
                                cwd=str(cwd or self.tree), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    def start_args(self, kind="suite", owner="lane-a", ttl="60", extra=(),
                   child=(), tree=None, db=None, cwd=None):
        return ["start", "--kind", kind, "--owner", owner,
                "--ttl-seconds", ttl,
                "--db", str(db or self.db), "--tree", str(tree or self.tree),
                "--observed", str(self.observed()), "--json", *extra, "--",
                *child]

    def finish(self, launcher, stop):
        """Let a waiting child exit and the launcher with it, whatever the verdict."""
        stop.write_text("go", encoding="utf-8")
        try:
            return launcher.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            launcher.kill()
            return launcher.communicate()


class Launcher(unittest.TestCase):
    # 5.1 STO-2 / D-5: the lease is taken before the first process starts, and the
    # child itself reports what it saw. No docstring on a registered test:
    # core/seed_runner.py reads the verdict from the method line.
    def test_the_lease_is_taken_before_the_first_process(self):
        with _temp(prefix="lease-first-") as tmp:
            work = Harness(tmp)
            report = run_lease.start(work.child(), kind="suite", owner="lane-a",
                                     ttl_seconds=60, db=work.db, tree=work.tree,
                                     observed=OBSERVED)
            self.assertTrue(report["ok"], report)
            seen = work.marker()
            self.assertIsNotNone(seen, "the child never started")
            self.assertIsNone(seen["error"], seen["error"])
            self.assertEqual(len(seen["held"]), 1,
                             "the child started before the lease was taken")
            self.assertEqual(seen["held"][0]["scope"],
                             os.path.normcase(str(work.tree.resolve())))
            self.assertEqual(report["child"]["pid"], seen["pid"])
            self.assertTrue(report["released"])
            self.assertEqual(report["launcher_exit"], 0)
            store = work.store()
            try:
                self.assertEqual(store.held(), [], "the lease outlived its run")
            finally:
                store.close()

    def test_two_runs_at_once_through_the_launcher(self):
        with _temp(prefix="lease-two-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            first = work.cli(work.start_args(child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"),
                            "the first run never started")
            try:
                second = work.cli(work.start_args(
                    owner="lane-b", child=work.child(marker="second.json")))
                out, err = second.communicate(timeout=180)
                self.assertEqual(second.returncode, run_lease.EXIT_REFUSED,
                                 out + err)
                payload = json.loads(out)
                self.assertEqual(payload["code"], ifc.LEASE_HELD)
                self.assertFalse(payload["started"])
                self.assertFalse((work.tree / "second.json").exists(),
                                 "the second run started a child")
                store = work.store()
                try:
                    held = store.held()
                    self.assertEqual(len(held), 1)
                    self.assertEqual(held[0].scope,
                                     os.path.normcase(str(work.tree.resolve())))
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        store.acquire("suite", str(work.tree), "lane-c",
                                      ttl_seconds=60)
                    self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
                finally:
                    store.close()
            finally:
                out, err = work.finish(first, stop)
            self.assertEqual(first.returncode, 0, out + err)
            # The same tree again, now free: a second ordinary run is fine.
            again = work.cli(work.start_args(child=work.child(marker="third.json")))
            out, err = again.communicate(timeout=180)
            self.assertEqual(again.returncode, 0, out + err)
            self.assertIsNotNone(work.marker("third.json"))

    def test_a_targeted_run_is_refused_while_a_full_run_holds_the_tree(self):
        with _temp(prefix="lease-target-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            full = work.cli(work.start_args(extra=["--target", "core/tests"],
                                            child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                targeted = work.cli(work.start_args(
                    kind="ab", owner="delegate-1",
                    extra=["--target", "core/tests/test_lease_store.py"],
                    child=work.child(marker="target.json")))
                out, err = targeted.communicate(timeout=180)
                self.assertEqual(targeted.returncode, run_lease.EXIT_REFUSED,
                                 out + err)
                payload = json.loads(out)
                self.assertEqual(payload["code"], ifc.LEASE_HELD)
                self.assertEqual(os.path.normcase(payload["report"]["scope"]),
                                 os.path.normcase(str(work.tree.resolve())),
                                 "the target moved the scope")
                self.assertFalse((work.tree / "target.json").exists())
                # A scope string of one's own is gone with the option: the
                # reviewer's bypass (`--scope delegate-1`) is a usage error now.
                bypass = work.cli(work.start_args(
                    extra=["--scope", "delegate-1"],
                    child=work.child(marker="bypass.json")))
                out, err = bypass.communicate(timeout=180)
                self.assertEqual(bypass.returncode, 2, out + err)
                self.assertFalse((work.tree / "bypass.json").exists())
            finally:
                work.finish(full, stop)

    def test_a_dead_runs_lease_is_reclaimed_by_the_next_start(self):
        with _temp(prefix="lease-dead-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            launcher = work.cli(work.start_args(ttl="0", child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            launcher.kill()
            launcher.wait(timeout=60)
            store = work.store()
            try:
                held = store.held()
                self.assertEqual(len(held), 1, "the dead run left no lease to reclaim")
                lease_id = held[0].lease_id
            finally:
                store.close()
            # The child still lives: the reclaim is refused and the next run waits.
            blocked = work.cli(work.start_args(child=work.child(marker="next.json")))
            out, err = blocked.communicate(timeout=180)
            self.assertEqual(blocked.returncode, run_lease.EXIT_REFUSED, out + err)
            self.assertEqual(json.loads(out)["code"], ifc.LEASE_HELD)
            self.assertIn("still live", out.replace("may still live", "still live"))
            self.assertFalse((work.tree / "next.json").exists())

            stop.write_text("go", encoding="utf-8")
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and not dead(work.marker()["pid"]):
                time.sleep(0.05)
            next_run = work.cli(work.start_args(child=work.child(marker="next.json")))
            out, err = next_run.communicate(timeout=180)
            self.assertEqual(next_run.returncode, 0, out + err)
            payload = json.loads(out)
            self.assertTrue(payload["started"])
            self.assertNotEqual(payload["lease"]["id"], lease_id,
                                "the new run took the dead run's lease")
            store = work.store()
            try:
                self.assertEqual(store.held(), [])
            finally:
                store.close()


class Exit(unittest.TestCase):
    # N2/N4: a child that fails is the launcher's own failure code, never the
    # child's number. No docstring: see Launcher above.
    def test_a_failing_child_is_a_launcher_failure(self):
        with _temp(prefix="lease-exit-") as tmp:
            work = Harness(tmp)
            run = work.cli(work.start_args(child=work.child(exit_code=3)))
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, run_lease.EXIT_STARTED_FAILED,
                             out + err)
            payload = json.loads(out)
            self.assertEqual(payload["code"], "child_failed")
            self.assertEqual(payload["child_exit"], 3)
            self.assertTrue(payload["started"])
            self.assertTrue(payload["released"])
            self.assertEqual(payload["launcher_exit"], run_lease.EXIT_STARTED_FAILED)

            # The clean twin: a child that exits 0 is the launcher's 0.
            clean = work.cli(work.start_args(child=work.child(marker="clean.json")))
            out, err = clean.communicate(timeout=180)
            self.assertEqual(clean.returncode, 0, out + err)
            self.assertTrue(json.loads(out)["ok"])

            # A child that itself exits 4 is not "refused, nothing started".
            four = work.cli(work.start_args(child=work.child(marker="four.json",
                                                             exit_code=4)))
            out, err = four.communicate(timeout=180)
            self.assertEqual(four.returncode, run_lease.EXIT_STARTED_FAILED,
                             out + err)
            payload = json.loads(out)
            self.assertTrue(payload["started"])
            self.assertEqual(payload["child_exit"], 4)

    def test_a_lease_that_was_not_released_is_not_a_pass(self):
        with _temp(prefix="lease-held-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            launcher = work.cli(work.start_args(ttl="2",
                                                child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            store = work.store()
            try:
                lease_id = store.held()[0].lease_id
                # The lead's break-glass release during the run (B1a).
                store.release_overdue(lease_id, "the-lead", "break glass", [])
            finally:
                store.close()
            out, err = work.finish(launcher, stop)
            self.assertEqual(launcher.returncode, run_lease.EXIT_STARTED_FAILED,
                             out + err)
            payload = json.loads(out)
            self.assertEqual(payload["code"], "lease_ended_elsewhere")
            self.assertFalse(payload["released"])
            self.assertEqual(payload["release_refused"], ifc.LEASE_NOT_HELD)

    def test_a_briefly_busy_store_does_not_lose_the_release(self):
        with _temp(prefix="lease-busy-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            launcher = work.cli(work.start_args(ttl="60",
                                                child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            holder = sqlite3.connect(str(work.db), timeout=1,
                                     check_same_thread=False)
            holder.execute("BEGIN IMMEDIATE")

            def free_the_store():
                # Longer than the store's own 5 s busy timeout (state_schema
                # BUSY_TIMEOUT_MS), shorter than the release retry window: only a
                # release that is retried lands.
                time.sleep(7.5)
                holder.execute("ROLLBACK")
                holder.close()

            thread = threading.Thread(target=free_the_store)
            thread.start()
            try:
                stop.write_text("go", encoding="utf-8")
                out, err = launcher.communicate(timeout=180)
            finally:
                thread.join(timeout=60)
            self.assertEqual(launcher.returncode, 0, out + err)
            payload = json.loads(out)
            self.assertTrue(payload["released"], payload)
            self.assertTrue(payload["ok"])

    def test_a_store_busy_through_the_release_window_is_named(self):
        with _temp(prefix="lease-busy2-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            launcher = work.cli(work.start_args(ttl="2",
                                                child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            holder = sqlite3.connect(str(work.db), timeout=1)
            holder.execute("BEGIN IMMEDIATE")
            try:
                stop.write_text("go", encoding="utf-8")
                out, err = launcher.communicate(timeout=180)
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            self.assertEqual(launcher.returncode, run_lease.EXIT_STARTED_FAILED,
                             out + err)
            payload = json.loads(out)
            self.assertEqual(payload["code"], "lease_not_released")
            self.assertFalse(payload["released"])
            # The lease is expired (ttl 2) and its child is dead: the next run
            # reclaims it by the store's rule and runs.
            again = work.cli(work.start_args(ttl="2",
                                             child=work.child(marker="again.json")))
            out, err = again.communicate(timeout=180)
            self.assertEqual(again.returncode, 0, out + err)
            self.assertIsNotNone(work.marker("again.json"))


class Record(unittest.TestCase):
    def test_a_reused_number_does_not_hold_the_lease(self):
        with _temp(prefix="lease-pid-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            running = work.cli(work.start_args(child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                marker = work.marker()
                store = work.store()
                try:
                    held = store.held()
                    self.assertEqual(len(held), 1)
                    recorded = held[0].processes
                    self.assertEqual(len(recorded), 1)
                    self.assertIsNotNone(recorded[0].created_at,
                                         "the lease records a bare pid number")
                    self.assertEqual(recorded[0].created_at,
                                     ifc.process_creation_time(marker["pid"]))
                finally:
                    store.close()
                sleeper = subprocess.Popen([sys.executable, "-c",
                                            "import time; time.sleep(60)"])
                try:
                    store = lease_store.LeaseStore(work.root / "impostor.db",
                                                   create=True)
                    try:
                        stale = store.acquire(
                            "suite", str(work.root / "tree-b"), "lane-b",
                            processes=[ifc.ProcessIdentity(sleeper.pid, "1")],
                            ttl_seconds=0)
                        store.reclaim(stale.lease_id, live=[])
                        self.assertEqual(store.held(), [])
                        real = ifc.ProcessIdentity(
                            sleeper.pid, ifc.process_creation_time(sleeper.pid))
                        live_lease = store.acquire(
                            "suite", str(work.root / "tree-c"), "lane-b",
                            processes=[real], ttl_seconds=0)
                        with self.assertRaises(ifc.InterfaceRefused) as caught:
                            store.reclaim(live_lease.lease_id, live=[])
                        self.assertEqual(caught.exception.code,
                                         ifc.LEASE_CHILD_ALIVE)
                    finally:
                        store.close()
                finally:
                    sleeper.kill()
                    sleeper.wait()
            finally:
                work.finish(running, stop)

    def test_an_unrecordable_child_is_killed_with_its_tree(self):
        with _temp(prefix="lease-record-") as tmp:
            work = Harness(tmp)
            real = lease_store.LeaseStore(work.db, create=True)
            stop = work.root / "stop"          # never written: only a kill ends it
            started_at = time.monotonic()
            try:
                exploding = ExplodingStore(real)
                with self.assertRaises(run_lease.RunRefused) as caught:
                    run_lease.start(work.child(wait=stop), kind="suite",
                                    owner="lane-a", ttl_seconds=60,
                                    db=work.db, tree=work.tree,
                                    observed=OBSERVED, store=exploding)
                self.assertEqual(caught.exception.code, "child_unrecorded")
                self.assertTrue(caught.exception.started)
                pid = exploding.pid
                self.assertIsNotNone(pid)
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline and not dead(pid):
                    time.sleep(0.05)
                self.assertTrue(dead(pid),
                                "the unrecorded child still runs: it was not "
                                "killed with its tree")
                # The child would wait 60 s on its own; a kill ends it at once.
                self.assertLess(time.monotonic() - started_at, 30,
                                "the run waited for the child instead of ending it")
                self.assertEqual(real.held(), [], "the lease was not given back")
            finally:
                real.close()


class ExplodingStore:
    """A real store that cannot record a child: B6's injected failure."""

    def __init__(self, real):
        self._real = real
        self.pid = None

    def __getattr__(self, name):
        return getattr(self._real, name)

    def add_process(self, lease_id, process, role=None):
        self.pid = process.pid
        raise sqlite3.OperationalError("database is locked")


class Paths(unittest.TestCase):
    def test_relative_paths_reach_the_child_intact(self):
        with _temp(prefix="lease-rel-") as tmp:
            work = Harness(tmp)
            text = "\n".join(f"step {n}: read and record" for n in range(1, 20))
            (work.root / "brief.txt").write_text(text, encoding="utf-8")
            run = work.cli(work.start_args(
                extra=["--out", "out", "--brief-file", "brief.txt",
                       "--session-id", "s-1", "--output", "report.json",
                       "--limit", "timeout_s=60"],
                child=work.child() + ["{brief}"]), cwd=work.root)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            payload = json.loads(out)
            path = Path(payload["brief"]["path"])
            self.assertTrue(path.is_absolute(), path)
            self.assertTrue(path.is_file(), path)
            marker = work.marker()
            self.assertEqual(marker["brief"], str(path),
                             "the child was not given the resolved brief")
            self.assertEqual(Path(marker["cwd"]).resolve(), work.tree.resolve())
            self.assertEqual(payload["child_log"], str((work.root / "out" / "child.log")))


class Refusals(unittest.TestCase):
    # One typed refusal per bad input, exit 4, and nothing started. No docstring
    # on the first: it is a registered control's acceptance test.
    def test_a_run_without_a_ttl_is_refused(self):
        with _temp(prefix="lease-refuse-") as tmp:
            work = Harness(tmp)
            run = work.cli(["start", "--kind", "suite", "--owner", "lane-a",
                            "--db", str(work.db), "--tree", str(work.tree),
                            "--observed", str(work.observed()), "--json", "--",
                            *work.child()])
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, run_lease.EXIT_REFUSED, out + err)
            payload = json.loads(out)
            self.assertEqual(payload["code"], "ttl_required")
            self.assertIn("--ttl-seconds", payload["detail"])

            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child(), kind="suite", owner="lane-a",
                                db=work.db, tree=work.tree, observed=OBSERVED)
            self.assertEqual(caught.exception.code, "ttl_required")
            self.assertFalse(work.db.exists(), "a store was opened before the ttl")

    def test_every_bad_input_is_one_typed_refusal(self):
        with _temp(prefix="lease-shapes-") as tmp:
            work = Harness(tmp)
            not_a_tree = work.root / "file.txt"
            not_a_tree.write_text("x", encoding="utf-8")
            cases = [
                ("tree_not_a_directory", dict(argv=work.child(), tree=not_a_tree)),
                ("run_kind_refused", dict(argv=work.child(), kind="bench")),
                ("argv_target_missing", dict(argv=[])),
                ("argv_target_missing", dict(argv=["--json", "x"])),
                ("brief_folder_missing", dict(brief_text="body\n")),
                ("out_not_a_directory", dict(brief_text="body\n", out=not_a_tree,
                                             session_id="s", output_file="r.json",
                                             limits={"t": 1})),
                ("store_refused", dict(db=work.root)),
                ("child_log_unwritable", dict(child_log=not_a_tree / "x.log")),
                ("cmd_target_refused", dict(argv=["run.cmd"])),
                ("shell_target_refused", dict(argv=["cmd.exe", "/c", "x"])),
            ]
            for code, overrides in cases:
                settings = dict(argv=work.child(), kind="suite", owner="lane-a",
                            ttl_seconds=60, db=work.db, tree=work.tree,
                            observed=OBSERVED)
                settings.update(overrides)
                if "argv" in settings and "{" in " ".join(settings["argv"]):
                    settings.update(session_id="s", output_file="r.json",
                                    limits={"t": 1}, out=work.root / "out")
                with self.subTest(code=code):
                    with self.assertRaises(run_lease.RunRefused) as caught:
                        run_lease.start(**settings)
                    self.assertEqual(caught.exception.code, code)
                    self.assertFalse(caught.exception.started)
            if work.db.exists():
                store = work.store()
                try:
                    self.assertEqual(store.held(), [], "a refusal left a lease")
                finally:
                    store.close()

    def test_a_brief_that_is_not_named_or_that_rides_in_argv_is_refused(self):
        with _temp(prefix="lease-brief-") as tmp:
            work = Harness(tmp)
            text = "\n".join(f"task line {n}: read and record" for n in range(1, 40))
            extra = dict(brief_text=text, out=work.root / "run", session_id="s",
                         output_file="report.json", limits={"timeout_s": 60})
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child() + [text], kind="suite",
                                owner="lane-a", ttl_seconds=60, db=work.db,
                                tree=work.tree, observed=OBSERVED, **extra)
            self.assertEqual(caught.exception.code, "argument_delivery_refused")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child(), kind="suite", owner="lane-a",
                                ttl_seconds=60, db=work.db, tree=work.tree,
                                observed=OBSERVED, **extra)
            self.assertEqual(caught.exception.code, "brief_not_named")
            self.assertFalse((work.tree / "marker.json").exists())
            if work.db.exists():
                store = work.store()
                try:
                    self.assertEqual(store.held(), [], "a refusal left the lease")
                finally:
                    store.close()
            # The clean twin: the brief travels by path and the child reads it.
            report = run_lease.start(work.child() + ["{brief}"], kind="suite",
                                     owner="lane-a", ttl_seconds=60, db=work.db,
                                     tree=work.tree, observed=OBSERVED, **extra)
            self.assertTrue(report["ok"], report)
            self.assertEqual(work.marker()["brief"], report["brief"]["path"])

    def test_a_gate_refusal_starts_nothing(self):
        with _temp(prefix="lease-cred-") as tmp:
            work = Harness(tmp)
            config = work.root / "launch.json"
            (work.root / "versions.lock.json").write_bytes(
                LAUNCH_FIXTURES.joinpath("versions.lock.json").read_bytes())
            config.write_text(json.dumps({
                "schema": launch_gate.SCHEMA, "lock": "versions.lock.json",
                "credentials": {"agent_key": "BVH_TEST_AGENT_KEY"},
                "surfaces": {}}), encoding="utf-8")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child(), kind="suite", owner="lane-a",
                                ttl_seconds=60, config=config, db=work.db,
                                tree=work.tree,
                                observed=json.loads(
                                    (LAUNCH_FIXTURES / "observed.ok.json")
                                    .read_text(encoding="utf-8")),
                                environ={})
            self.assertEqual(caught.exception.code, "credential_missing")
            self.assertFalse(caught.exception.started)
            self.assertFalse((work.tree / "marker.json").exists())
            self.assertFalse(work.db.exists(), "a store was opened before the gate")

            report = run_lease.start(
                work.child(), kind="suite", owner="lane-a", ttl_seconds=60,
                config=config, db=work.db, tree=work.tree,
                observed=json.loads((LAUNCH_FIXTURES / "observed.ok.json")
                                    .read_text(encoding="utf-8")),
                environ={"BVH_TEST_AGENT_KEY": "value-1234-not-a-real-key"})
            self.assertTrue(report["ok"], report)
            self.assertIsNotNone(work.marker())
            self.assertNotIn("value-1234", json.dumps(report))


class Overdue(unittest.TestCase):
    def test_a_lease_past_its_end_yields_a_page_row(self):
        with _temp(prefix="lease-page-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            launcher = work.cli(work.start_args(ttl="0", child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                self.assertEqual(run_lease.status(str(work.db))["overdue"], [])
                store = work.store()
                try:
                    lease = store.held()[0]
                finally:
                    store.close()
                after = (datetime.strptime(lease.ends_at, "%Y-%m-%dT%H:%M:%SZ")
                         + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
                report = run_lease.status(str(work.db), now=after)
                self.assertEqual(len(report["overdue"]), 1, report)
                row = report["overdue"][0]
                self.assertEqual(row["page"], "lease_overdue")
                self.assertEqual(row["lease_id"], lease.lease_id)
                self.assertGreaterEqual(row["overdue_seconds"], 3600)

                done = work.cli(["status", "--db", str(work.db), "--now", after])
                out, err = done.communicate(timeout=180)
                self.assertEqual(done.returncode, run_lease.EXIT_PAGE, out + err)
                self.assertIn("PAGE lease_overdue", out)
                # The page is the fact; its delivery is S7a's, not claimed here.
            finally:
                work.finish(launcher, stop)

    def test_status_of_a_store_that_is_not_a_store_is_typed(self):
        with _temp(prefix="lease-status-") as tmp:
            folder = Path(tmp) / "not-a-store"
            folder.write_text("x", encoding="utf-8")
            with self.assertRaises(schema_refused()) as caught:
                run_lease.status(str(folder))
            self.assertIn("store", str(caught.exception).lower())


def schema_refused():
    import state_schema
    return state_schema.SchemaRefused


if __name__ == "__main__":
    unittest.main()
