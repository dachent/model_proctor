"""P08: the shipped launcher — gate, lease, brief, child, release (STO-2).

Every run here is a real process the test starts, on a real `control.db` in a
temp folder, with the lock's readings supplied as a fixture (this machine has no
pinned toolset). Nothing reaches the network or the harness state folder.
"""
import json
import os
import subprocess
import sys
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


def wait_for(path, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path(path).exists():
            return True
        time.sleep(0.02)
    return False


class Harness:
    """One temp tree, one temp store, and the child's argv."""

    def __init__(self, root):
        self.root = Path(root)
        self.tree = self.root / "tree"
        self.tree.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "control.db"

    def child(self, marker, wait=None, exit_code=0, name="marker.json"):
        argv = [sys.executable, str(CHILD), "--db", str(self.db),
                "--lib", str(REPO_ROOT / "core"),
                "--marker", str(self.tree / name), "--exit", str(exit_code)]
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

    def finish(self, launcher, stop):
        """Let a waiting child exit and the launcher with it, whatever the verdict."""
        stop.write_text("go", encoding="utf-8")
        try:
            return launcher.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            launcher.kill()
            return launcher.communicate()


class Launcher(unittest.TestCase):
    # 5.1 STO-2 / D-5: the lease is taken before the first process starts, and
    # the child itself reports what it saw. No docstring on a registered test:
    # core/seed_runner.py reads the verdict from the method line.
    def test_the_lease_is_taken_before_the_first_process(self):
        with tempfile.TemporaryDirectory(prefix="lease-first-") as tmp:
            work = Harness(tmp)
            report = run_lease.start(work.child(None), kind="suite",
                                     owner="lane-a", db=work.db,
                                     tree=work.tree, observed=OBSERVED)
            self.assertTrue(report["ok"], report)
            seen = work.marker()
            self.assertIsNotNone(seen, "the child never started")
            self.assertIsNone(seen["error"])
            self.assertEqual(len(seen["held"]), 1,
                             "the child started before the lease was taken")
            self.assertEqual(seen["held"][0]["scope"],
                             os.path.normcase(str(work.tree.resolve())))
            self.assertEqual(report["child"]["pid"], seen["pid"])
            self.assertTrue(report["released"])
            store = work.store()
            try:
                self.assertEqual(store.held(), [], "the lease outlived its run")
            finally:
                store.close()

    def test_two_runs_one_lease_through_the_launcher(self):
        with tempfile.TemporaryDirectory(prefix="lease-two-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            first = work.cli(["start", "--kind", "suite", "--owner", "lane-a",
                              "--db", str(work.db), "--tree", str(work.tree),
                              "--observed", str(work.observed()),
                              "--", *work.child(None, wait=stop)])
            self.assertTrue(wait_for(work.tree / "marker.json"),
                            "the first run never started")
            try:
                second = work.cli(["start", "--kind", "suite", "--owner", "lane-b",
                                   "--db", str(work.db), "--tree", str(work.tree),
                                   "--observed", str(work.observed()),
                                   "--json", "--",
                                   *work.child(None, name="second.json")])
                out, err = second.communicate(timeout=120)
                self.assertEqual(second.returncode, run_lease.EXIT_REFUSED, out + err)
                self.assertEqual(json.loads(out)["code"], ifc.LEASE_HELD)
                self.assertFalse((work.tree / "second.json").exists(),
                                 "the second run started a child")

                # The refusal is the store's: the same scope refuses a direct acquire,
                # and exactly one lease is held.
                store = work.store()
                try:
                    held = store.held()
                    self.assertEqual(len(held), 1)
                    self.assertEqual(held[0].scope,
                                     os.path.normcase(str(work.tree.resolve())))
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        store.acquire("suite", str(work.tree), "lane-c")
                    self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
                finally:
                    store.close()
            finally:
                out, err = work.finish(first, stop)
            self.assertEqual(first.returncode, 0, out + err)
            store = work.store()
            try:
                self.assertEqual(store.held(), [], "the lease was not released")
            finally:
                store.close()

    def test_a_targeted_delegate_run_is_refused_while_a_full_run_holds_suite(self):
        with tempfile.TemporaryDirectory(prefix="lease-target-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            full = work.cli(["start", "--kind", "suite", "--owner", "lane-a",
                             "--db", str(work.db), "--tree", str(work.tree),
                             "--target", "core/tests",
                             "--observed", str(work.observed()),
                             "--", *work.child(None, wait=stop)])
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                targeted = work.cli(["start", "--kind", "ab", "--owner", "delegate-1",
                                     "--db", str(work.db), "--tree", str(work.tree),
                                     "--target", "core/tests/test_lease_store.py",
                                     "--observed", str(work.observed()),
                                     "--json", "--",
                                     *work.child(None, name="target.json")])
                out, err = targeted.communicate(timeout=120)
                self.assertEqual(targeted.returncode, run_lease.EXIT_REFUSED, out + err)
                payload = json.loads(out)
                self.assertEqual(payload["code"], ifc.LEASE_HELD)
                self.assertEqual(
                    os.path.normcase(payload["report"]["scope"]),
                    os.path.normcase(str(work.tree.resolve())),
                    "the target moved the scope")
                self.assertFalse((work.tree / "target.json").exists())

                # The clean twin of the scope rule: the target's own path, used as a
                # scope, is free — so the refusal above came from the tree, not luck.
                # The store accepts that target string as a scope when nothing
                # holds the tree, so the refusal came from the tree's lease.
                other = lease_store.LeaseStore(work.root / "other.db", create=True)
                try:
                    spare = other.acquire("ab", str(work.tree / "core" / "tests"),
                                          "delegate-1")
                    other.release(spare.lease_id, "delegate-1")
                finally:
                    other.close()
            finally:
                work.finish(full, stop)

    def test_a_reused_number_does_not_hold_the_lease(self):
        with tempfile.TemporaryDirectory(prefix="lease-pid-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            running = work.cli(["start", "--kind", "suite", "--owner", "lane-a",
                                "--db", str(work.db), "--tree", str(work.tree),
                                "--observed", str(work.observed()),
                                "--", *work.child(None, wait=stop)])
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

                # A live process that got a recorded number is not the recorded one.
                sleeper = subprocess.Popen([sys.executable, "-c",
                                            "import time; time.sleep(60)"])
                try:
                    impostor_db = work.root / "impostor.db"
                    store = lease_store.LeaseStore(impostor_db, create=True)
                    try:
                        stale = store.acquire(
                            "suite", str(work.root / "tree-b"), "lane-b",
                            processes=[ifc.ProcessIdentity(sleeper.pid, "1")],
                            ttl_seconds=0)
                        # The number is not the process: the lease is reclaimable.
                        store.reclaim(stale.lease_id, live=[])
                        self.assertEqual(store.held(), [])
                        real = ifc.ProcessIdentity(
                            sleeper.pid, ifc.process_creation_time(sleeper.pid))
                        self.assertNotEqual(real.created_at, "1")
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

    def test_a_missing_credential_starts_no_child(self):
        with tempfile.TemporaryDirectory(prefix="lease-cred-") as tmp:
            work = Harness(tmp)
            config = work.root / "launch.json"
            (work.root / "versions.lock.json").write_bytes(
                LAUNCH_FIXTURES.joinpath("versions.lock.json").read_bytes())
            config.write_text(json.dumps({
                "schema": launch_gate.SCHEMA, "lock": "versions.lock.json",
                "credentials": {"agent_key": "BVH_TEST_AGENT_KEY"},
                "surfaces": {}}), encoding="utf-8")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child(None), kind="suite", owner="lane-a",
                                config=config, db=work.db, tree=work.tree,
                                observed=json.loads(
                                    (LAUNCH_FIXTURES / "observed.ok.json")
                                    .read_text(encoding="utf-8")),
                                environ={})
            self.assertEqual(caught.exception.code, "credential_missing")
            self.assertFalse((work.tree / "marker.json").exists(),
                             "a child started before the credential was checked")
            self.assertFalse(work.db.exists(), "a store was opened before the gate")

            report = run_lease.start(
                work.child(None), kind="suite", owner="lane-a", config=config,
                db=work.db, tree=work.tree,
                observed=json.loads((LAUNCH_FIXTURES / "observed.ok.json")
                                    .read_text(encoding="utf-8")),
                environ={"BVH_TEST_AGENT_KEY": "value-1234-not-a-real-key"})
            self.assertTrue(report["ok"], report)
            self.assertIsNotNone(work.marker())

    def test_an_argument_delivery_of_the_brief_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="lease-brief-") as tmp:
            work = Harness(tmp)
            text = "\n".join(f"task line {n}: read and record" for n in range(1, 40))
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(
                    work.child(None) + [text], kind="suite", owner="lane-a",
                    db=work.db, tree=work.tree, observed=OBSERVED,
                    brief_text=text, out=work.root / "run",
                    session_id="session_1", output_file="report.json",
                    limits={"timeout_s": 60})
            self.assertEqual(caught.exception.code, "argument_delivery_refused")
            self.assertFalse((work.tree / "marker.json").exists())

            report = run_lease.start(
                work.child(None) + ["{brief}"], kind="suite", owner="lane-a",
                db=work.db, tree=work.tree, observed=OBSERVED,
                brief_text=text, out=work.root / "run", session_id="session_1",
                output_file="report.json", limits={"timeout_s": 60})
            self.assertTrue(report["ok"], report)
            self.assertTrue(Path(report["brief"]["path"]).is_file())
            delivered = work.marker()
            self.assertEqual(delivered["brief"], report["brief"]["path"],
                             "the child was not given the brief's path")
            store = work.store()
            try:
                self.assertEqual(store.held(), [], "the refusal left the lease held")
            finally:
                store.close()

    def test_a_run_that_dies_leaves_its_lease_to_the_rules(self):
        with tempfile.TemporaryDirectory(prefix="lease-dies-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            launcher = work.cli(["start", "--kind", "suite", "--owner", "lane-a",
                                 "--db", str(work.db), "--tree", str(work.tree),
                                 "--ttl-seconds", "0",
                                 "--observed", str(work.observed()),
                                 "--", *work.child(None, wait=stop)])
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                store = work.store()
                try:
                    held = store.held()
                    self.assertEqual(len(held), 1)
                    lease_id = held[0].lease_id
                finally:
                    store.close()
                launcher.kill()
                launcher.wait(timeout=60)
                store = work.store()
                try:
                    # Nothing but the lease rules may end this lease: still held.
                    self.assertEqual([one.lease_id for one in store.held()],
                                     [lease_id])
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        store.reclaim(lease_id, live=[])
                    self.assertEqual(caught.exception.code, ifc.LEASE_CHILD_ALIVE,
                                     "the dead run's child was not seen as alive")
                finally:
                    store.close()

                stop.write_text("go", encoding="utf-8")
                store = work.store()
                try:
                    deadline = time.monotonic() + 60
                    while time.monotonic() < deadline:
                        try:
                            store.reclaim(lease_id, live=[])
                            break
                        except ifc.InterfaceRefused:
                            time.sleep(0.05)
                    self.assertEqual(store.held(), [],
                                     "the lease outlived both the run and its child")
                finally:
                    store.close()
            finally:
                stop.write_text("go", encoding="utf-8")
                if launcher.poll() is None:
                    launcher.kill()
                launcher.communicate()


class Refusals(unittest.TestCase):
    # The launcher's own refusals, each before anything is started; the store and
    # the lease are left clean. No docstring: see Launcher above.
    def test_the_launcher_refuses_what_it_cannot_name_or_start(self):
        with tempfile.TemporaryDirectory(prefix="lease-refuse-") as tmp:
            work = Harness(tmp)
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start([], kind="suite", owner="lane-a", db=work.db,
                                tree=work.tree, observed=OBSERVED)
            self.assertEqual(caught.exception.code, "argv_target_missing")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(["--json", "x"], kind="suite", owner="lane-a",
                                db=work.db, tree=work.tree, observed=OBSERVED)
            self.assertEqual(caught.exception.code, "argv_target_missing")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start([sys.executable], kind="bench", owner="lane-a",
                                db=work.db, tree=work.tree, observed=OBSERVED)
            self.assertEqual(caught.exception.code, "run_kind_refused")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child(None) + ["{brief}"], kind="suite",
                                owner="lane-a", db=work.db, tree=work.tree,
                                observed=OBSERVED, brief_text="body\n",
                                out=None, session_id="s", output_file="r.json",
                                limits={"timeout_s": 5})
            self.assertEqual(caught.exception.code, "brief_folder_missing")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child(None), kind="suite", owner="lane-a",
                                db=work.db, tree=work.tree, observed=OBSERVED,
                                brief_text="body\n", out=work.root / "run",
                                session_id="s", output_file="r.json",
                                limits={"timeout_s": 5})
            self.assertEqual(caught.exception.code, "brief_not_named")
            # A target that cannot be started is `spawn_failed`, and the lease is
            # released rather than left for the sweeper.
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(["no-such-program-for-this-test"], kind="suite",
                                owner="lane-a", db=work.db, tree=work.tree,
                                observed=OBSERVED)
            self.assertEqual(caught.exception.code, "spawn_failed")
            store = work.store()
            try:
                self.assertEqual(store.held(), [], "a failed spawn left the lease")
            finally:
                store.close()


class Overdue(unittest.TestCase):
    def test_a_lease_past_its_end_yields_a_page_row(self):
        with tempfile.TemporaryDirectory(prefix="lease-page-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            launcher = work.cli(["start", "--kind", "suite", "--owner", "lane-a",
                                 "--db", str(work.db), "--tree", str(work.tree),
                                 "--ttl-seconds", "0",
                                 "--observed", str(work.observed()),
                                 "--", *work.child(None, wait=stop)])
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                # Within the grace nothing pages; past the end it does.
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
                out, err = done.communicate(timeout=120)
                self.assertEqual(done.returncode, run_lease.EXIT_PAGE, out + err)
                self.assertIn("PAGE lease_overdue", out)
                # The page is the fact; its delivery is S7a's, not claimed here.
            finally:
                work.finish(launcher, stop)


if __name__ == "__main__":
    unittest.main()
