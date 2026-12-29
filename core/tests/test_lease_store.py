#!/usr/bin/env python3
"""core/lease_store.py: run leases, slot leases and the one remote-write holder.

STO-2 (plan rows 55, 61 and the 5.1 STO-2 row), the slot rows GOV-6 counts
(4.3 S2), and the rule that a fact a write depends on is read again inside the
write's transaction (round 3, N1 and N2).

Every store is a `control.db` this test creates under a temporary directory
whose `wt` and `cache` roots are pointed at it; nothing touches a real governor
root, this machine's running loop or the network, and nothing here deletes a
folder (the worktree close is the second PR, `step/S2-P05-B`).

The process identities are real Windows processes this test spawns (4.3a item
6). The two states a real process cannot be put in (a creation time that cannot
be read for a *running* pid, and an unobservable one) are reached through pid 4
and through a read that is made to fail; both are marked where they are used.

No test asserts on a timing limit. The module runs in well under 25 s.

Run: python -m unittest core.tests.test_lease_store -v
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import state_schema  # noqa: E402

SLEEPER = "import time; time.sleep(120)"
ENV_KEYS = ("BVH_PATH_WT", "BVH_PATH_CACHE", "BVH_ROOT", "BVH_PATH_HARNESS_ROOT")


def force_remove(path):
    """Remove a temporary tree this test created."""
    shutil = __import__("shutil")
    try:
        shutil.rmtree(str(path), ignore_errors=False)
    except OSError:
        shutil.rmtree(str(path), ignore_errors=True)


class Clock:
    """The injected clock: a fixed UTC start, moved by the test."""

    def __init__(self, start=(2026, 12, 21, 0, 0, 0)):
        self.now = datetime(*start, tzinfo=timezone.utc)

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, minutes=0, hours=0):
        self.now += timedelta(minutes=minutes, hours=hours)


def acquire_retrying(store, args, deadline_s=120):
    """`acquire`, retrying lock_held: a busy store is a retry, not a verdict.

    LOCK_HELD means another writer held the store for a moment (this box under
    load), not that the lease was taken; the rule under test is the overlap
    check inside the transaction, which only a settling race can show.
    """
    deadline = time.time() + deadline_s
    while True:
        try:
            store.acquire(*args)
            return "held"
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.LOCK_HELD and time.time() < deadline:
                time.sleep(0.05)
                continue
            return exc.code


class LeaseCase(unittest.TestCase):
    """One store per test, in its own temp dir, with the class roots redirected."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lease-store-"))
        self.addCleanup(force_remove, self.tmp)
        self.db = self.tmp / "control.db"
        self.root = self.tmp / "harness"
        self.wt = self.root / "wt"
        self.cache = self.root / "cache"
        for folder in (self.wt, self.cache):
            folder.mkdir(parents=True)
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
        os.environ["BVH_ROOT"] = str(self.root)
        os.environ["BVH_PATH_HARNESS_ROOT"] = str(self.root)
        os.environ["BVH_PATH_WT"] = str(self.wt)
        os.environ["BVH_PATH_CACHE"] = str(self.cache)
        self.addCleanup(self._restore_env)
        self.store = self.open_store()

    def _restore_env(self):
        for key in ENV_KEYS:
            if self._saved[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = self._saved[key]

    def open_store(self, create=True, clock=None):
        store = lease_store.LeaseStore(self.db, create=create, clock=clock)
        self.addCleanup(store.close)
        return store

    def other_connection(self):
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        return conn

    def tree(self, name="lane", files=("a.txt",)):
        path = self.wt / name
        for relative in files:
            spot = path / relative
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text("x" * 32, encoding="utf-8")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def spawn(self, code=SLEEPER, cwd=None):
        """A real child process, and the identity Windows gives it."""
        child = subprocess.Popen([sys.executable, "-c", code],
                                 cwd=str(cwd) if cwd else None)
        self.addCleanup(self.reap, child)
        created = ifc.process_creation_time(child.pid)
        self.assertIsNotNone(
            created, "the child's creation time could not be read: the process "
                     "identity of 4.3a item 6 is the Windows FILETIME, and this "
                     "test does not pass where it cannot be read")
        return child, ifc.ProcessIdentity(child.pid, created)

    @staticmethod
    def reap(child):
        if child.poll() is None:
            child.kill()
        try:
            child.wait(timeout=60)
        except subprocess.TimeoutExpired:  # pragma: no cover - a stuck child
            pass

    def refuse(self, code, call, *args, **kwargs):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code,
                         f"refused as {caught.exception.code}: "
                         f"{caught.exception.detail}")
        return caught.exception

    def held(self, scope=None):
        return [one.lease_id for one in self.store.held(scope)]

    def held_folders(self):
        rows = self.other_connection().execute(
            "SELECT tmp_dir FROM leases WHERE state='held' "
            "AND kind='worktree' AND tmp_dir IS NOT NULL").fetchall()
        return [row["tmp_dir"] for row in rows]


class RemoteWrite(LeaseCase):
    """sto-2-second-remote-write-lease-refused (4.3 S2; 5 #61; 5.1 SoT I4)."""

    def test_a_second_holder_is_refused(self):
        first = self.store.acquire_remote_write("example/repo", "run-1",
                                                (ifc.ProcessIdentity(4242, "7"),),
                                                300)
        self.assertEqual(first.kind, "remote_write")
        for spelling in ("Example/Repo", "EXAMPLE/REPO", "example/repo/",
                         "example/repo.git", "https://github.com/example/repo",
                         "git@github.com:example/repo.git", " example/repo "):
            with self.subTest(spelling=spelling):
                self.refuse(ifc.LEASE_HELD, self.store.acquire_remote_write,
                            spelling, "run-2", (), 300)
        self.assertEqual(self.held("Example/Repo"), [first.lease_id])
        self.assertEqual(self.store.release(first.lease_id, "run-1").state,
                         "released")
        third = self.store.acquire_remote_write("Example/Repo", "run-2", (), 300)
        self.assertNotEqual(third.lease_id, first.lease_id)

    def test_a_repo_that_is_not_owner_name_is_refused(self):
        for spelling in ("", "   ", "repo", "owner/repo/extra", "https://x/",
                         "a//b"):
            with self.subTest(spelling=spelling):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.store.acquire_remote_write(
                        spelling, "run-1", (ifc.ProcessIdentity(4000, "1"),), 60)
                self.assertIn(caught.exception.code,
                              (ifc.LEASE_INVALID, ifc.ARGUMENT_MISSING))

    def test_a_direct_remote_write_scope_is_normalised_too(self):
        """Should-fix 10: the kind's rule holds however the lease is acquired."""
        first = self.store.acquire(
            "remote_write", "https://github.com/Example/Repo.git", "run-1",
            (ifc.ProcessIdentity(4000, "1"),), 300)
        self.assertEqual(first.scope, "example/repo")
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "remote_write", "example/repo", "run-2", (), 300, None)


class Race(LeaseCase):
    """N1: two holders of one folder, under real contention."""

    CHILD = r"""
import os, sys, time
sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import lease_store
store = lease_store.LeaseStore(sys.argv[2])
print("ready", flush=True)
deadline = time.monotonic() + 120   # seconds: the other racer may start late
while not os.path.exists(sys.argv[3]):
    if time.monotonic() > deadline:
        print("timeout", flush=True)
        raise SystemExit(2)
    time.sleep(0.002)
names = sys.argv[4:]
for index, folder in enumerate(names):
    try:
        store.acquire("worktree", "L%s" % folder, sys.argv[5], (), 300, folder)
    except ifc.InterfaceRefused:
        pass
print("done", flush=True)
store.close()
"""

    def test_overlapping_folders_have_one_holder_under_contention(self):
        groups = 4
        folders = []
        for group in range(groups):
            base = self.wt / ("f%02d" % group)
            (base / "x" / "y").mkdir(parents=True)
            folders += [str(base), str(base / "x"), str(base / "x" / "y")]
        start = self.tmp / "start"
        children = []
        for number in range(2):
            # every process walks every group, so parents and children collide
            children.append(subprocess.Popen(
                [sys.executable, "-c", self.CHILD, str(ROOT / "core"),
                 str(self.db), str(start), f"run-{number}"] + folders,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        self.addCleanup(self.reap_all, children)
        for child in children:
            line = child.stdout.readline().strip()
            if line != "ready":
                self.fail(f"a racer did not start: {child.stderr.read()}")
        start.write_text("go", encoding="utf-8")
        for child in children:
            child.stdout.read()
            child.wait(timeout=180)
            child.stdout.close()
            child.stderr.close()
        held = self.held_folders()
        self.assertTrue(held, "the race acquired nothing")
        for one in held:
            for other in held:
                if other is one:
                    continue
                self.assertFalse(
                    one == other or one.startswith(other + os.sep)
                    or other.startswith(one + os.sep),
                    f"two leases hold one folder or overlapping folders: "
                    f"{one} and {other}")

    def test_the_overlap_check_runs_inside_the_transaction(self):
        """N1, deterministically: a second writer between the check and the write.

        A second connection on the same file is released against the same
        folder while this acquire is between its overlap check and its insert.
        With the check inside `BEGIN IMMEDIATE` that writer cannot land until
        the lease is written, and then it is refused; with the check outside,
        both land and one folder has two holders.
        """
        parent = self.wt / "grp"
        child = parent / "child"
        child.mkdir(parents=True)
        outcome = []
        threads = []
        started = threading.Event()
        finished = threading.Event()
        real = lease_store.LeaseStore._other_folders

        paused = []

        def slow_check(store_self, key, scope=None, kind=None,
                       owner=None, exclude=None, conn=None):
            """Check first, then let a second writer run before the insert."""
            found = real(store_self, key, scope=scope, kind=kind,
                         owner=owner, exclude=exclude, conn=conn)
            if store_self is not self.store or paused:
                return found
            paused.append(True)

            def go():
                # its own connection, opened in its own thread (SQLite binds one)
                racer = lease_store.LeaseStore(self.db)
                started.set()
                try:
                    outcome.append(acquire_retrying(
                        racer, ("worktree", "racer", "B", (), 30, str(child))))
                finally:
                    racer.close()
                    finished.set()

            thread = threading.Thread(target=go, daemon=True)
            threads.append(thread)
            thread.start()
            started.wait(5)
            finished.wait(2)      # blocked while our transaction is open
            return found

        lease_store.LeaseStore._other_folders = slow_check
        self.addCleanup(setattr, lease_store.LeaseStore, "_other_folders", real)
        self.assertEqual(
            acquire_retrying(self.store,
                             ("worktree", "owner", "A", (), 30, str(parent))),
            "held")
        for thread in threads:
            thread.join(15)
        self.assertEqual(outcome, [ifc.LEASE_HELD],
                         f"the second writer was not refused: {outcome}")
        self.assertEqual(self.held("owner"), self.held("owner"))
        self.assertEqual(self.held("racer"), [])
        self.assertEqual(len(self.held_folders()), 1,
                         "one folder has two holders")

    def reap_all(self, children):
        for child in children:
            self.reap(child)


class Suite(LeaseCase):
    """sto-2-two-runs-one-lease (5.1 STO-2 row): one lease under a real race."""

    RACE = r"""
import os, sys, time
sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import lease_store
store = lease_store.LeaseStore(sys.argv[2])
print("ready", flush=True)
deadline = time.time() + 60
while not os.path.exists(sys.argv[3]):
    if time.time() > deadline:
        print("timeout", flush=True)
        raise SystemExit(2)
    time.sleep(0.002)
try:
    lease = store.acquire("suite", "sprint-1", sys.argv[4], (), 300, None)
except ifc.InterfaceRefused as exc:
    print("refused:" + exc.code, flush=True)
else:
    print("held:" + lease.lease_id, flush=True)
store.close()
"""

    def test_two_runs_started_at_once(self):
        start = self.tmp / "start"
        children = []
        for number in range(3):
            children.append(subprocess.Popen(
                [sys.executable, "-c", self.RACE, str(ROOT / "core"),
                 str(self.db), str(start), f"run-{number}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        self.addCleanup(self.reap_all, children)
        for child in children:
            line = child.stdout.readline().strip()
            if line != "ready":
                self.fail(f"a racer did not start: {child.stderr.read()}")
        start.write_text("go", encoding="utf-8")
        outcomes = []
        for child in children:
            outcomes.append(child.stdout.read().strip())
            child.wait(timeout=120)
            child.stdout.close()
            child.stderr.close()
        held = [one for one in outcomes if one.startswith("held:")]
        refused = [one for one in outcomes if one == "refused:lease_held"]
        self.assertEqual(len(held), 1,
                         f"one run must get the lease; outcomes {outcomes}")
        self.assertEqual(len(refused), 2,
                         f"every other run must be refused; outcomes {outcomes}")
        self.assertEqual(self.held("sprint-1"), [held[0].split(":", 1)[1]])

    def test_a_full_run_and_a_targeted_run_exclude_each_other(self):
        self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", "SPRINT-1", "run-2", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "suite", "sprint-1", "run-2", (), 300, None)

    def reap_all(self, children):
        for child in children:
            self.reap(child)


class Reclaim(LeaseCase):
    """sto-2-expired-lease-living-child-held (5.1 STO-2 row) and N2."""

    def test_a_living_or_unreadable_child_holds(self):
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-live", "run-1", (live,), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id, ())
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id,
                    (live,))
        other = self.store.acquire("worktree", "lane-unreadable", "run-1", (), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    other.lease_id, (ifc.ProcessIdentity(child.pid, None),))
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")
        self.assertEqual(self.held("lane-live"), [])

    def test_a_child_recorded_during_the_walk_is_not_reclaimed_past(self):
        """N2: the process rows are compared again inside the transaction."""
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-race", "run-1", (dead,), 0,
                                   None)
        real = lease_store._descendants
        done = []

        def watcher(pids, created, depth_cap=32):
            if not done:
                done.append(True)
                # a second writer records a living child while the walk runs
                other = state_schema.open_control(self.db)
                try:
                    other.execute(
                        "INSERT INTO lease_processes(lease_id, pid, created_at) "
                        "VALUES(?, ?, ?)", (lease.lease_id, live.pid,
                                            live.created_at))
                finally:
                    other.close()
            return real(pids, created, depth_cap)

        lease_store._descendants = watcher
        self.addCleanup(setattr, lease_store, "_descendants", real)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id,
                    ())
        self.assertEqual(self.held("lane-race"), [lease.lease_id])

    def test_a_lease_changed_during_the_walk_is_not_reclaimed(self):
        """N2: the lease row is compared again inside the transaction."""
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        lease = self.store.acquire("worktree", "lane-moved", "run-1", (dead,), 0,
                                   None)
        real = lease_store._descendants
        done = []

        def watcher(pids, created, depth_cap=32):
            if not done:
                done.append(True)
                other = lease_store.LeaseStore(self.db)
                try:
                    other.release(lease.lease_id, "run-1")
                finally:
                    other.close()
            return real(pids, created, depth_cap)

        lease_store._descendants = watcher
        self.addCleanup(setattr, lease_store, "_descendants", real)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.reclaim, lease.lease_id, ())

    def test_a_living_descendant_holds(self):
        code = ("import subprocess,sys;"
                "p=subprocess.Popen([sys.executable,'-c',"
                "'import time;time.sleep(120)']);"
                "print(p.pid,flush=True);sys.stdin.read()")
        parent = subprocess.Popen([sys.executable, "-c", code],
                                  stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(parent.kill)
        grandchild = int(parent.stdout.readline().strip())
        self.addCleanup(self.kill_pid, grandchild)
        parent.stdin.close()
        parent.wait(timeout=120)
        created = ifc.process_creation_time(parent.pid)
        lease = self.store.acquire("worktree", "lane-tree", "run-1",
                                   (ifc.ProcessIdentity(parent.pid, created),),
                                   0, None)
        error = self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                            lease.lease_id, ())
        self.assertIn(str(grandchild), error.detail)
        self.kill_pid(grandchild)
        deadline = time.time() + 20
        while time.time() < deadline and lease_store._running(grandchild) is True:
            time.sleep(0.05)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")

    def test_a_living_grandchild_holds_beside_an_older_orphan(self):
        """r29: the scene above with a second, older orphan in the table -- the
        grandchild is named and the orphan is not (the loaded machine's red)."""
        root_pid, middle_pid, grand_pid, orphan_pid = 42001, 42002, 42003, 42000
        born = 638000000000000000
        real_table = lease_store._process_table
        real_running = lease_store._running
        real_created = lease_store.ifc.process_creation_time
        times = {root_pid: str(born), middle_pid: str(born + 200),
                 grand_pid: str(born + 400),
                 orphan_pid: str(born - 360 * 10 ** 7)}

        def table():
            return {middle_pid: root_pid, grand_pid: middle_pid,
                    orphan_pid: root_pid, os.getpid(): 0}

        def running(pid):
            if pid in (root_pid, middle_pid):
                return False
            if pid in (grand_pid, orphan_pid):
                return True
            return real_running(pid)

        def created(pid):
            return times.get(pid, real_created(pid))

        lease_store._process_table = table
        lease_store._running = running
        lease_store.ifc.process_creation_time = created
        self.addCleanup(setattr, lease_store, "_process_table", real_table)
        self.addCleanup(setattr, lease_store, "_running", real_running)
        self.addCleanup(setattr, lease_store.ifc, "process_creation_time",
                        real_created)
        lease = self.store.acquire("worktree", "lane-orphan-tree", "run-1",
                                   (ifc.ProcessIdentity(root_pid, str(born)),),
                                   0, None)
        error = self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                            lease.lease_id, ())
        self.assertIn(str(grand_pid), error.detail)
        self.assertNotIn(str(orphan_pid), error.detail)

    def test_a_reused_number_with_a_living_child_holds(self):
        """B1 (round 5): in doubt the lease is held, not freed.

        The recorded parent is gone, its number is now a younger process, and
        an older child of the recorded process is alive: the lease is held, and
        the lead's release_overdue is the way out.
        """
        root_pid, child_pid = 41001, 41002
        real_table = lease_store._process_table
        real_running = lease_store._running
        real_created = lease_store.ifc.process_creation_time
        times = {child_pid: "1000"}

        def table():
            return {child_pid: root_pid, os.getpid(): 0}

        def running(pid):
            if pid == root_pid:
                return True               # the number now names another process
            if pid == child_pid:
                return True
            return real_running(pid)

        def created(pid):
            if pid == root_pid:
                return "9000"             # younger than the recorded parent
            return times.get(pid, real_created(pid))

        lease_store._process_table = table
        lease_store._running = running
        lease_store.ifc.process_creation_time = created
        self.addCleanup(setattr, lease_store, "_process_table", real_table)
        self.addCleanup(setattr, lease_store, "_running", real_running)
        self.addCleanup(setattr, lease_store.ifc, "process_creation_time",
                        real_created)
        lease = self.store.acquire("suite", "reused", "run-1",
                                   (ifc.ProcessIdentity(root_pid, "5000"),), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id, ())
        self.assertEqual(self.held("reused"), [lease.lease_id])
        self.assertEqual(self.store.release_overdue(
            lease.lease_id, "lead-1", "the way out", ()).state, "released")

    def test_a_snapshot_that_cannot_be_taken_holds(self):
        """Should-fix 7: a failed walk is unreadable, never 'no children'."""
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        lease = self.store.acquire("suite", "snap", "run-1", (dead,), 0, None)
        real = lease_store._process_table
        lease_store._process_table = lambda: None
        self.addCleanup(setattr, lease_store, "_process_table", real)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_a_creation_time_of_the_wrong_shape_holds_a_running_pid(self):
        child, live = self.spawn()
        for bad in ("", "not-a-time", "2026-01-01T00:00:00"):
            with self.subTest(bad=bad):
                lease = self.store.acquire("worktree", "lane-shape", "run-1",
                                           (ifc.ProcessIdentity(child.pid, bad),),
                                           0, None)
                self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                            lease.lease_id, ())
                self.store.release_overdue(lease.lease_id, "lead-1", "cleanup",
                                           ())

    def test_a_running_pid_whose_creation_time_cannot_be_read_is_held(self):
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-noread", "run-1", (live,),
                                   0, None)
        saved = lease_store.ifc.process_creation_time
        lease_store.ifc.process_creation_time = lambda pid: None
        self.addCleanup(setattr, lease_store.ifc, "process_creation_time", saved)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_an_unobservable_process_is_held(self):
        """Should-fix 2: a process this login cannot observe never frees a lease.

        The runner's login is an administrator and observes processes this lane
        cannot, so the unobservable answer is injected: `_running` returns None
        for the recorded pid, which is exactly what an `OpenProcess` refusal
        other than "no such process" produces, and the lease must be held.
        """
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-unobservable", "run-1",
                                   (live,), 0, None)
        saved = lease_store._running

        def blind(pid):
            return None if pid == live.pid else saved(pid)

        lease_store._running = blind
        self.addCleanup(setattr, lease_store, "_running", saved)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())
        self.assertEqual(self.held("lane-unobservable"), [lease.lease_id])

    def test_an_error_reading_a_process_is_unreadable(self):
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-error", "run-1", (live,), 0,
                                   None)
        saved = lease_store._running
        lease_store._running = lambda pid: None
        self.addCleanup(setattr, lease_store, "_running", saved)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_an_unexpired_lease_is_not_reclaimed(self):
        lease = self.store.acquire("worktree", "lane-young", "run-1", (), 600,
                                   None)
        self.refuse(ifc.LEASE_NOT_EXPIRED, self.store.reclaim, lease.lease_id,
                    ())
        self.refuse(ifc.LEASE_NOT_EXPIRED, self.store.release_overdue,
                    lease.lease_id, "lead-1", "cleanup", ())

    def test_an_unexpired_lease_whose_owner_died_is_reclaimed_for_a_writer(self):
        """LED-4 R24: the owner's death is the evidence; the end time is not.

        A governor killed inside a write leaves a lease with a minute left and
        no process of its own. `dead_owner=True` reclaims it — after every
        recorded process and descendant has been shown dead — and still refuses
        a living owner, which is `lease_child_alive`.
        """
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-dead", "run-1", (live,),
                                   600, None)
        self.kill_pid(child.pid)
        child.wait()
        got = self.store.reclaim(lease.lease_id, (), dead_owner=True)
        self.assertEqual(got.state, "reclaimed")
        child2, live2 = self.spawn()
        lease2 = self.store.acquire("worktree", "lane-live", "run-1", (live2,),
                                    600, None)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                    lease2.lease_id, (), dead_owner=True)
        self.assertEqual(self.held("lane-live"), [lease2.lease_id])

    def test_a_dead_owner_reclaim_with_no_process_row_is_refused(self):
        """The death that cannot be shown is not assumed (LED-4 R24).

        A lease with no recorded process — a restored store's, or one whose rows
        were never written — refuses `dead_owner=True` as unreadable, and stays
        held: only its owner or the lead's release_overdue frees it.
        """
        lease = self.store.acquire("worktree", "lane-empty", "run-1", (), 600,
                                   None)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, (), dead_owner=True)
        self.assertEqual(self.held("lane-empty"), [lease.lease_id])

    @staticmethod
    def kill_pid(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class Identity(LeaseCase):
    """sto-2-reused-pid-not-alive (5.1 STO-2 row R24)."""

    def test_a_reused_pid_is_not_alive(self):
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-true", "run-1", (live,), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id, ())
        reused = ifc.ProcessIdentity(child.pid, str(int(live.created_at) + 1))
        self.assertFalse(reused.same_process(live))
        stale = self.store.acquire("worktree", "lane-reused", "run-1", (reused,),
                                   0, None)
        self.assertEqual(self.store.reclaim(stale.lease_id, ()).state,
                         "reclaimed")
        supplied = self.store.acquire("worktree", "lane-supplied", "run-1", (), 0,
                                      None)
        self.assertEqual(self.store.reclaim(supplied.lease_id, (reused,)).state,
                         "reclaimed")

    def patch_processes(self, table, running, created):
        """One fixed process table, so the rule is proven, not timed."""
        real = (lease_store._process_table, lease_store._running,
                ifc.process_creation_time)
        lease_store._process_table = lambda: dict(table)
        lease_store._running = lambda pid: running.get(int(pid))
        ifc.process_creation_time = lambda pid: created.get(int(pid))

        def restore():
            (lease_store._process_table, lease_store._running,
             ifc.process_creation_time) = real
        self.addCleanup(restore)

    def test_a_reused_number_s_children_are_not_our_descendants(self):
        """r26: proven another process's -- the number now holds "200" and the
        child "300" was born after it."""
        self.patch_processes({2000: 1056}, {1056: True, 2000: True},
                             {1056: "200", 2000: "300"})
        self.assertEqual(lease_store._descendants([1056], {1056: "100"}),
                         ([], []),
                         "a child proven to be the number's new holder's was "
                         "called ours")

    def test_a_child_older_than_the_new_holder_is_ours(self):
        """r26 (B1's rule): a child older than the process now at the number
        cannot be that process's, so it may be our dead process's: held."""
        self.patch_processes({2000: 1056}, {1056: True, 2000: True},
                             {1056: "200", 2000: "150"})
        self.assertEqual(lease_store._descendants([1056], {1056: "100"}),
                         ([2000], []),
                         "a child older than the new holder was dropped")

    def test_a_proven_stranger_s_children_are_not_queued(self):
        """r27 (a): a child proven the new holder's is not walked -- below it
        nothing can be proven any more, and its grandchildren are not ours."""
        self.patch_processes({2000: 1056, 3000: 2000},
                             {1056: True, 2000: True, 3000: True},
                             {1056: "200", 2000: "300", 3000: "400"})
        self.assertEqual(lease_store._descendants([1056], {1056: "100"}),
                         ([], []),
                         "a proven stranger's grandchild held the lease")

    def test_a_child_of_the_holder_s_own_time_is_no_proof(self):
        """r27 (b): a child with the same creation time as the holder is no
        proof -- a time cannot be earlier than its own parent's: held."""
        self.patch_processes({2000: 1056}, {1056: True, 2000: True},
                             {1056: "200", 2000: "200"})
        self.assertEqual(lease_store._descendants([1056], {1056: "100"}),
                         ([2000], []),
                         "a child of the holder's own time was called a stranger")

    def test_a_holder_older_than_the_record_proves_nothing(self):
        """r28 (a): the clock stepped back, so the process now at the number is
        OLDER than the one we recorded; that proves nothing, and our own living
        child keeps the lease held."""
        self.patch_processes({100: 1, 200: 100}, {100: True, 200: True},
                             {100: "8000", 200: "10005"})
        lease = self.store.acquire("worktree", "lane-clock", "run-1",
                                   (ifc.ProcessIdentity(100, "10000"),), 0, None)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id, ())

    def test_a_chain_longer_than_the_walk_is_held(self):
        """r28 (b): the walk stops at its cap with parents still queued; what it
        did not walk is unreadable, not absent -- a living depth-33 descendant
        keeps the lease held."""
        table = {1000 + step: 999 + step for step in range(1, 34)}
        running = {pid: False for pid in range(1000, 1033)}
        running[1033] = True
        created = {pid: "100" for pid in range(1000, 1033)}
        created[1033] = "300"
        self.patch_processes(table, running, created)
        lease = self.store.acquire("worktree", "lane-deep", "run-1",
                                   (ifc.ProcessIdentity(1000, "100"),), 0, None)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_an_orphan_an_hour_older_than_its_parent_is_not_ours(self):
        """r29: a child born an hour before the time recorded for its parent
        cannot be its child -- a long-lived orphan whose parent's number was
        reused -- so it holds nothing."""
        born = 638000000000000000
        hour = 360 * 10 ** 7
        self.patch_processes({2000: 1056}, {1056: False, 2000: True},
                             {1056: str(born), 2000: str(born - hour)})
        lease = self.store.acquire("worktree", "lane-orphan", "run-1",
                                   (ifc.ProcessIdentity(1056, str(born)),), 0,
                                   None)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")

    def test_an_orphan_four_minutes_older_is_held(self):
        """r29: four minutes earlier is inside the domain's clock slack -- in
        doubt, held."""
        born = 638000000000000000
        self.patch_processes({2000: 1056}, {1056: False, 2000: True},
                             {1056: str(born),
                              2000: str(born - 4 * 60 * 10 ** 7)})
        lease = self.store.acquire("worktree", "lane-inside", "run-1",
                                   (ifc.ProcessIdentity(1056, str(born)),), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id,
                    ())

    def test_an_orphan_exactly_five_minutes_older_is_held(self):
        """r29: exactly the slack is not MORE than it -- held."""
        born = 638000000000000000
        self.patch_processes({2000: 1056}, {1056: False, 2000: True},
                             {1056: str(born),
                              2000: str(born - lease_store.CLOCK_SKEW_100NS)})
        lease = self.store.acquire("worktree", "lane-exact", "run-1",
                                   (ifc.ProcessIdentity(1056, str(born)),), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id,
                    ())

    def test_a_stranger_s_younger_child_is_not_walked(self):
        """r29: below a stranger nothing is ours either, so its subtree is not
        walked and its own living child holds nothing."""
        born = 638000000000000000
        hour, half = 360 * 10 ** 7, 30 * 60 * 10 ** 7
        self.patch_processes({2000: 1056, 3000: 2000},
                             {1056: False, 2000: True, 3000: True},
                             {1056: str(born), 2000: str(born - hour),
                              3000: str(born - half)})
        lease = self.store.acquire("worktree", "lane-below", "run-1",
                                   (ifc.ProcessIdentity(1056, str(born)),), 0,
                                   None)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")

    def test_a_living_recorded_process_holds_whatever_its_children(self):
        """r29: the recorded process itself alive is a hold, read before any
        child -- a stranger child never dismisses it."""
        born = 638000000000000000
        hour = 360 * 10 ** 7
        self.patch_processes({2000: 1056}, {1056: True, 2000: True},
                             {1056: str(born), 2000: str(born - hour)})
        lease = self.store.acquire("worktree", "lane-parent", "run-1",
                                   (ifc.ProcessIdentity(1056, str(born)),), 0,
                                   None)
        error = self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                            lease.lease_id, ())
        self.assertIn("1056", error.detail)

    def test_the_refusal_names_every_living_descendant(self):
        """r29: every living descendant with its creation time, ten at most and
        then how many more, so the next loaded-machine red explains itself."""
        born = 638000000000000000
        children = {1000 + step: 1056 for step in range(1, 13)}
        running = {1056: False}
        created = {1056: str(born)}
        for pid in children:
            running[pid] = True
            created[pid] = str(born + pid)
        self.patch_processes(children, running, created)
        lease = self.store.acquire("worktree", "lane-many", "run-1",
                                   (ifc.ProcessIdentity(1056, str(born)),), 0,
                                   None)
        error = self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                            lease.lease_id, ())
        for pid in range(1001, 1011):
            self.assertIn(f"pid {pid} (created {born + pid})", error.detail)
        self.assertNotIn("pid 1011", error.detail)
        self.assertIn("and 2 more", error.detail)

    def test_an_orphan_of_our_own_dead_process_is_still_seen(self):
        """r26: nothing holds the number, and the child outlived our process."""
        self.patch_processes({2000: 1056}, {1056: False, 2000: True},
                             {1056: None, 2000: "200"})
        self.assertEqual(lease_store._descendants([1056], {1056: "100"}),
                         ([2000], []))

    def test_add_process_never_re_identifies_a_living_process(self):
        child, live = self.spawn()
        lease = self.store.acquire("suite", "ow", "run-1", (live,), 0, None)
        self.refuse(ifc.LEASE_INVALID, self.store.add_process, lease.lease_id,
                    ifc.ProcessIdentity(child.pid, "5"))
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id, ())

    def test_add_process_follows_a_reused_pid_once_it_is_dead(self):
        child, live = self.spawn()
        child.kill()
        child.wait(timeout=120)
        lease = self.store.acquire("suite", "reuse", "run-1", (live,), 0, None)
        updated = self.store.add_process(lease.lease_id,
                                         ifc.ProcessIdentity(live.pid, "9"))
        self.assertEqual(updated.processes[0].created_at, "9")
        self.assertEqual(len(updated.processes), 1)

    def test_add_process_refuses_an_ended_lease(self):
        lease = self.store.acquire("suite", "ended", "run-1", (), 300, None)
        self.store.release(lease.lease_id, "run-1")
        self.refuse(ifc.LEASE_NOT_HELD, self.store.add_process, lease.lease_id,
                    ifc.ProcessIdentity(4242, "1"))

    def test_add_process_refuses_a_row_that_changed_under_it(self):
        """The transaction rule, on the second writing method."""
        child, live = self.spawn()
        child.kill()
        child.wait(timeout=120)
        lease = self.store.acquire("suite", "moved", "run-1", (live,), 0, None)
        real = lease_store.LeaseStore._state_of
        done = []

        def watcher(process):
            if not done:
                done.append(True)
                other = state_schema.open_control(self.db)
                try:
                    other.execute(
                        "UPDATE lease_processes SET created_at='9' "
                        "WHERE lease_id=? AND pid=?", (lease.lease_id, live.pid))
                finally:
                    other.close()
            return real(process)

        lease_store.LeaseStore._state_of = staticmethod(watcher)
        self.addCleanup(setattr, lease_store.LeaseStore, "_state_of",
                        staticmethod(real))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.add_process, lease.lease_id,
                    ifc.ProcessIdentity(live.pid, "7"))



class Order(LeaseCase):
    """B1: the same process again is a no-op, and the lead can always release."""

    def test_the_leads_release_accepts_the_leases_own_list(self):
        child, live = self.spawn()
        lease = self.store.acquire("suite", "own", "run-1", (live,), 0, None)
        released = self.store.release_overdue(lease.lease_id, "lead-1", "past",
                                              lease.processes)
        self.assertEqual(released.state, "released")
        self.assertEqual(len(released.processes), 1,
                         "the recorded rows stay as they are")
        self.assertIn("lead's list", released.note or "")

    def test_a_pid_listed_twice_is_one_row(self):
        child, live = self.spawn()
        lease = self.store.acquire("suite", "twice", "run-1", (), 0, None)
        released = self.store.release_overdue(
            lease.lease_id, "lead-1", "past", (live, live))
        self.assertEqual(released.state, "released")
        self.assertEqual(len(released.processes), 0,
                         "the lead's list is evidence in the note, not a row")

    def test_acquire_with_a_duplicate_process_records_one_row(self):
        child, live = self.spawn()
        lease = self.store.acquire("suite", "dup", "run-1", (live, live), 300,
                                   None)
        self.assertEqual(len(lease.processes), 1)

    def test_an_exited_descendant_does_not_hide_a_living_grandchild(self):
        """B2: the middle process is gone; the grandchild below it still holds.

        The chain is made explicit (a dead root, a dead middle, a living
        grandchild) so the rule is exact; `Reclaim.test_a_living_descendant_holds`
        shows the same on real processes.
        """
        root_pid, middle_pid, grand_pid = 40001, 40002, 40003
        real_table = lease_store._process_table
        real_running = lease_store._running
        real_created = lease_store.ifc.process_creation_time
        times = {root_pid: "1000", middle_pid: "2000", grand_pid: "3000"}

        def table():
            return {middle_pid: root_pid, grand_pid: middle_pid,
                    os.getpid(): 0}

        def running(pid):
            if pid in (root_pid, middle_pid):
                return False
            if pid == grand_pid:
                return True
            return real_running(pid)

        def created(pid):
            return times.get(pid, real_created(pid))

        lease_store._process_table = table
        lease_store._running = running
        lease_store.ifc.process_creation_time = created
        self.addCleanup(setattr, lease_store, "_process_table", real_table)
        self.addCleanup(setattr, lease_store, "_running", real_running)
        self.addCleanup(setattr, lease_store.ifc, "process_creation_time",
                        real_created)
        lease = self.store.acquire("suite", "lane-mid", "run-1",
                                   (ifc.ProcessIdentity(root_pid, "1000"),), 0,
                                   None)
        error = self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                            lease.lease_id, ())
        self.assertIn(str(grand_pid), error.detail)

        def gone(pid):
            if pid in (root_pid, middle_pid, grand_pid):
                return False
            return real_running(pid)

        lease_store._running = gone
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")

    @staticmethod
    def kill_pid(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class Page(LeaseCase):
    """sto-2-lease-past-end-pages (5.1 STO-2 row R24; the S7a leg delivers it)."""

    def test_a_lease_past_its_end_pages_after_fifteen_minutes(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("worktree", "lane-old", "run-1", (), 300, None)

        def scan(**kwargs):
            return store.overdue(grace_seconds=lease_store.OVERDUE_GRACE_SECONDS,
                                 **kwargs)

        clock.advance(minutes=9)
        self.assertEqual(scan(), [])
        clock.advance(minutes=6)
        self.assertEqual(scan(), [])
        clock.advance(minutes=5)
        self.assertEqual(scan(), [],
                         "a lease exactly 15 min past its end is not paged")
        clock.advance(minutes=4)
        rows = scan()
        self.assertEqual(len(rows), 1, f"one overdue lease pages once: {rows}")
        page = rows[0]
        self.assertEqual(page["lease_id"], lease.lease_id)
        self.assertEqual(page["kind"], "worktree")
        self.assertEqual(page["page"], "lease_overdue")
        self.assertGreaterEqual(page["overdue_seconds"], 19 * 60)
        store.release(lease.lease_id, "run-1")
        self.assertEqual(scan(), [])

    def test_the_default_grace_is_the_frozen_sixty_seconds(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        store.acquire("ci", "grace", "run-1", (), 300, None)
        clock.advance(minutes=7)       # 2 min past its end
        rows = store.overdue()
        self.assertEqual([row["page"] for row in rows], ["lease_overdue"])

    def test_a_released_lease_never_pages(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("worktree", "lane-done", "run-1", (), 300, None)
        store.release(lease.lease_id, "run-1")
        clock.advance(hours=2)
        self.assertEqual(store.overdue(), [])

    def test_one_unreadable_row_is_reported_and_hides_no_other(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        good = store.acquire("ci", "good", "run-1", (), 300, None)
        bad = store.acquire("ci", "bad", "run-1", (), 300, None)
        conn = self.other_connection()
        conn.execute("UPDATE leases SET ends_at='2026-12-21T00:00:00' WHERE id=?",
                     (bad.lease_id,))
        clock.advance(minutes=30)
        rows = {row["lease_id"]: row for row in store.overdue()}
        self.assertEqual(set(rows), {good.lease_id, bad.lease_id})
        self.assertEqual(rows[bad.lease_id]["page"], "lease_unreadable")
        self.assertIsNone(rows[bad.lease_id]["overdue_seconds"])
        self.assertEqual(rows[good.lease_id]["page"], "lease_overdue")
        self.refuse(ifc.LEASE_INVALID, store.reclaim, bad.lease_id, ())


class Leftover(LeaseCase):
    """A worktree on disk is not released or reclaimed; the lead can always free."""

    def test_release_refuses_a_worktree_still_on_disk(self):
        tree = self.tree("lane-r")
        lease = self.store.acquire("worktree", "lane-r", "run-1", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-1")
        self.assertEqual(len(self.held("lane-r")), 1)

    def test_release_refuses_an_empty_worktree(self):
        tree = self.wt / "lane-empty"
        tree.mkdir()
        lease = self.store.acquire("worktree", "lane-empty", "run-1", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-1")
        self.assertTrue(tree.is_dir())

    def test_reclaim_refuses_a_worktree_still_on_disk(self):
        tree = self.tree("lane-q")
        lease = self.store.acquire("worktree", "lane-q", "run-1", (), 0,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.reclaim, lease.lease_id, ())

    def test_the_leads_release_overdue_always_frees_and_records(self):
        tree = self.tree("lane-lead")
        lease = self.store.acquire("worktree", "lane-lead", "run-1",
                                   (ifc.ProcessIdentity(4242, "1"),), 0,
                                   str(tree))
        released = self.store.release_overdue(lease.lease_id, "lead-1",
                                              "past its end", ())
        self.assertEqual(released.state, "released")
        self.assertIn("leftover at release", released.note or "")
        self.assertTrue((tree / "a.txt").is_file(),
                        "the lead's release must not delete the tree")

    def test_the_leads_release_frees_past_an_unreadable_entry(self):
        """Should-fix 11: what the lead passes never blocks a release."""
        lease = self.store.acquire("suite", "odd", "run-1", (), 0, None)
        released = self.store.release_overdue(
            lease.lease_id, "lead-1", "past its end",
            (ifc.ProcessIdentity(0, "1"), ifc.ProcessIdentity(4242, None)))
        self.assertEqual(released.state, "released")
        self.assertIn("unreadable at release", released.note or "")
        self.assertEqual(len(released.processes), 0,
                         "no row is written from the lead's list")

    def test_someone_elses_lease_is_not_released(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-2")
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, "no-such-lease",
                    "run-1")
        self.assertEqual(self.store.release(lease.lease_id, "run-1").state,
                         "released")

    def test_release_overdue_keeps_the_recorded_processes(self):
        child, live = self.spawn()
        lease = self.store.acquire("suite", "ev", "run-1", (live,), 0, None)
        released = self.store.release_overdue(lease.lease_id, "lead-1", "x",
                                              (ifc.ProcessIdentity(4242, "1"),))
        recorded = {(one.pid, one.created_at) for one in released.processes}
        self.assertEqual(recorded, {(live.pid, live.created_at)},
                         "the recorded row is kept, the list is not added")
        self.assertIn("lead's list", released.note or "")


class Expiry(LeaseCase):
    """An expired lease keeps its scope until it is reclaimed (STO-2)."""

    def test_an_expired_lease_still_holds_its_scope(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 0, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "suite", "sprint-1", "run-2", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", "sprint-1", "run-2", (), 300, None)
        self.assertEqual(len(self.held("sprint-1")), 1)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")
        fresh = self.store.acquire("suite", "sprint-1", "run-2", (), 300, None)
        self.assertNotEqual(fresh.lease_id, lease.lease_id)


class Slot(LeaseCase):
    """GOV-6's slot rows: one per session, linked, and freeable when gone."""

    def test_one_slot_per_session_and_only_its_holder_releases(self):
        slot = self.store.acquire_slot("s1/a", "sid-1", None, 300)
        self.assertIsNotNone(slot.ends_at)
        self.refuse(ifc.LEASE_HELD, self.store.acquire_slot,
                    "s1/b", "sid-1", None, 300)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release_slot, slot.slot_id,
                    "sid-2")
        self.assertEqual([one.slot_id for one in self.store.held_slots("s1/a")],
                         [slot.slot_id])
        self.assertEqual(self.store.release_slot(slot.slot_id, "sid-1").state,
                         "released")
        self.assertEqual(self.store.held_slots(), [])
        self.refuse(ifc.ARGUMENT_MISSING, self.store.acquire_slot,
                    "", "sid-2", None, 300)
        self.refuse(ifc.ARGUMENT_MISSING, self.store.release_slot, "", "sid-2")

    def test_a_slot_records_the_session_lease_it_belongs_to(self):
        child, live = self.spawn()
        session = self.store.acquire("session", "SID-9", "run-1", (live,), 300,
                                     None)
        slot = self.store.acquire_slot("s1/a", "sid-9", None, 1)
        self.assertEqual(self.store.slot_link(slot.slot_id), session.lease_id,
                         "the link is found with the key's case rule")
        unnamed = self.store.acquire_slot("s1/a", "sid-8", None, 60)
        self.assertIsNone(self.store.slot_link(unnamed.slot_id))
        named = self.store.acquire_slot("s1/b", "sid-7", None, 60,
                                        lease_id=session.lease_id)
        self.assertEqual(self.store.slot_link(named.slot_id), session.lease_id)

    def test_an_unknown_lease_id_is_refused(self):
        """Should-fix 6."""
        self.refuse(ifc.ARGUMENT_MISSING, self.store.acquire_slot,
                    "s1/a", "sid", None, 60, lease_id="no-such-lease")
        released = self.store.acquire("session", "sid-x", "run-1", (), 300, None)
        self.store.release(released.lease_id, "run-1")
        self.refuse(ifc.ARGUMENT_MISSING, self.store.acquire_slot,
                    "s1/a", "sid", None, 60, lease_id=released.lease_id)

    def test_an_ended_slot_whose_session_is_dead_is_freed(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        child, live = self.spawn()
        store.acquire("session", "sid-dead", "run-1", (live,), 300, None)
        slot = store.acquire_slot("s1/a", "sid-dead", None, 60)
        self.refuse(ifc.LEASE_NOT_EXPIRED, store.reclaim_slot, slot.slot_id, ())
        clock.advance(minutes=2)
        self.refuse(ifc.LEASE_CHILD_ALIVE, store.reclaim_slot, slot.slot_id, ())
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(store.reclaim_slot(slot.slot_id, ()).state,
                         "reclaimed")

    def test_a_slot_with_no_link_is_not_reclaimed_without_evidence(self):
        """Should-fix 9."""
        clock = Clock()
        store = self.open_store(clock=clock)
        slot = store.acquire_slot("s1/a", "sid-nolink", None, 60)
        clock.advance(minutes=2)
        self.refuse(ifc.ARGUMENT_MISSING, store.reclaim_slot, slot.slot_id, ())
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        self.assertEqual(store.reclaim_slot(slot.slot_id, (dead,)).state,
                         "reclaimed")

    def test_a_slot_inside_its_time_is_not_reclaimed(self):
        slot = self.store.acquire_slot("s1/a", "sid-live", None, 300)
        self.refuse(ifc.LEASE_NOT_EXPIRED, self.store.reclaim_slot,
                    slot.slot_id, ())
        no_end = self.store.acquire_slot("s1/a", "sid-none", None, 0)
        self.refuse(ifc.LEASE_NOT_EXPIRED, self.store.reclaim_slot,
                    no_end.slot_id, ())


class Held(LeaseCase):
    """`held()` and `held_slots()` never return None; [] is an answer."""

    def test_the_answers_are_lists(self):
        self.assertEqual(self.store.held(), [])
        self.assertEqual(self.store.held("nothing"), [])
        self.assertEqual(self.store.held_slots(), [])
        self.assertEqual(self.store.held_slots("nothing"), [])
        self.assertEqual(self.store.overdue(), [])

    def test_a_worktree_scope_that_is_a_path_matches_its_key(self):
        """Should-fix 10: a path scope is normalised like a folder."""
        lease = self.store.acquire("worktree", str(self.wt / "lane-p"), "A", (),
                                   300, None)
        self.assertEqual(self.held(str(self.wt).upper() + "\\LANE-P"),
                         [lease.lease_id])



class Spelling(LeaseCase):
    """B3: one function makes the key for every path, wherever it is given."""

    def test_a_scope_that_is_a_path_and_a_tmp_dir_meet(self):
        folder = self.wt / "same"
        folder.mkdir()
        self.store.acquire("worktree", str(folder), "A", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "worktree", "lane-same", "B", (), 300, str(folder))

    def test_a_child_scope_meets_the_parent_tmp_dir(self):
        parent = self.wt / "par"
        child = parent / "kid"
        child.mkdir(parents=True)
        self.store.acquire("worktree", "lane-par", "A", (), 300, str(parent))
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "worktree", str(child), "B", (), 300, None)

    def test_an_8_3_spelling_of_a_folder_that_does_not_exist_yet(self):
        long_folder = self.wt / "longfolder"
        long_folder.mkdir()
        short = None
        import ctypes
        buffer = ctypes.create_unicode_buffer(1024)
        written = ctypes.windll.kernel32.GetShortPathNameW(
            str(long_folder), buffer, len(buffer))
        short = buffer.value if written else None
        if short and os.path.normcase(short) != os.path.normcase(str(long_folder)):
            self.store.acquire("worktree", "lane-short", "A", (), 300,
                               os.path.join(short, "not-created-yet"))
            self.refuse(ifc.LEASE_HELD, self.store.acquire,
                        "worktree", "lane-long", "B", (), 300,
                        str(long_folder / "not-created-yet"))
        self.store.acquire("worktree", "lane-first", "C", (), 300,
                           str(long_folder / "later"))
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "worktree", "lane-later", "D", (), 300,
                    str(long_folder / "later"))

    def test_a_suite_scope_that_is_a_path_is_one_folder(self):
        folder = self.wt / "suite-path"
        folder.mkdir()
        self.store.acquire("suite", str(folder), "A", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", str(folder).upper(), "B", (), 300, None)

    def test_a_unicode_case_spelling_is_one_holder(self):
        self.store.acquire("suite", "\u00c9t\u00e9", "A", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", "\u00e9t\u00e9", "B", (), 300, None)

    def test_a_scope_with_surrounding_space_is_the_same_scope(self):
        self.store.acquire("suite", "  sprint-9  ", "A", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", "sprint-9", "B", (), 300, None)


class Store(LeaseCase):
    """A store of the wrong shape refuses; it is never read as 'no leases'."""

    def test_a_store_without_the_lease_tables_refuses(self):
        path = self.tmp / "control.db"
        conn = state_schema.open_control(path, create=True)
        for table in ("lease_processes", "slot_leases", "leases"):
            conn.execute("DROP TABLE %s" % table)
        conn.close()
        with self.assertRaises(state_schema.SchemaRefused) as caught:
            lease_store.LeaseStore(path)
        self.assertEqual(caught.exception.code, "schema_incomplete")

    def test_a_trace_store_is_not_read_as_a_control_store(self):
        trace = self.tmp / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        with self.assertRaises(state_schema.SchemaRefused) as caught:
            lease_store.LeaseStore(trace)
        # it is another schema: refused as not this shape, or as the older
        # control version it claims to be — never opened, never read as empty
        self.assertIn(caught.exception.code,
                      ("schema_incomplete", "upgrade_required"))

    def test_an_unreadable_file_refuses(self):
        empty = self.tmp / "empty.db"
        empty.write_bytes(b"")
        garbage = self.tmp / "garbage.db"
        garbage.write_bytes(b"not a store at all" * 10)
        folder = self.tmp / "a-directory"
        folder.mkdir()
        for path in (empty, garbage, folder):
            with self.assertRaises(state_schema.SchemaRefused) as caught:
                lease_store.LeaseStore(path)
            self.assertEqual(caught.exception.code, "store_unreadable")
        with self.assertRaises(state_schema.SchemaRefused) as caught:
            lease_store.LeaseStore(self.tmp / "absent.db")
        self.assertEqual(caught.exception.code, "store_missing")

    def test_two_stores_on_one_file_see_one_lease(self):
        store = self.open_store()
        lease = store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        other = self.open_store(create=False)
        self.assertEqual([one.lease_id for one in other.held()], [lease.lease_id])
        self.assertEqual(other.release(lease.lease_id, "run-1").state,
                         "released")
        self.assertEqual(store.held("sprint-1"), [])


class Busy(LeaseCase):
    """B5: a busy store refuses a retryable code, never a raw sqlite3 error."""

    def test_a_busy_store_refuses_lock_held(self):
        self.store._conn.execute("PRAGMA busy_timeout=200")
        other = self.other_connection()
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        other.execute("BEGIN IMMEDIATE")
        self.addCleanup(self.rollback, other)
        self.refuse(ifc.LOCK_HELD, self.store.acquire,
                    "ci", "busy", "run-2", (), 60)
        self.refuse(ifc.LOCK_HELD, self.store.release, lease.lease_id, "run-1")
        self.refuse(ifc.LOCK_HELD, self.store.acquire_slot,
                    "s1/a", "sid-busy", None, 60)
        self.rollback(other)
        self.assertEqual(self.store.release(lease.lease_id, "run-1").state,
                         "released")

    @staticmethod
    def rollback(connection):
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass


class Guard(LeaseCase):
    """The one-holder rule holds on every verb, not only on INSERT."""

    def test_a_replace_cannot_take_a_held_scope(self):
        held = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        conn = self.other_connection()
        for statement in (
            "INSERT OR REPLACE INTO leases(id, kind, scope, owner_id, "
            "granted_at, ends_at, state) VALUES('X-1', 'suite', 'sprint-1', "
            "'run-2', 't', 't', 'held')",
            "INSERT OR REPLACE INTO leases(id, kind, scope, owner_id, "
            "granted_at, ends_at, state) VALUES(?, 'suite', 'sprint-1', "
            "'run-2', 't', 't', 'held')",
            "DELETE FROM leases WHERE scope='sprint-1'",
        ):
            args = (held.lease_id,) if "?" in statement else ()
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                conn.execute(statement, args)
            self.assertIn("lease_held", str(caught.exception))
        self.assertEqual(self.held("sprint-1"), [held.lease_id])

    def test_a_released_lease_is_final(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        self.store.release(lease.lease_id, "run-1")
        conn = self.other_connection()
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            conn.execute("UPDATE leases SET owner_id='run-2' WHERE id=?",
                         (lease.lease_id,))
        self.assertIn("lease_final", str(caught.exception))


class Utc(LeaseCase):
    """Should-fix 9: UTC only, so a zone change never moves an expiry."""

    def test_the_store_writes_utc_with_a_zone_marker(self):
        lease = self.store.acquire("ci", "utc", "A", (), 60, None)
        self.assertTrue(lease.ends_at.endswith("Z"), lease.ends_at)

    def test_the_default_clock_is_utc(self):
        lease = self.store.acquire("ci", "wall", "A", (), 3600, None)
        ends = datetime.strptime(lease.ends_at,
                                 lease_store.TIME_FORMAT).replace(
            tzinfo=timezone.utc)
        gap = abs((ends - (datetime.now(timezone.utc)
                           + timedelta(seconds=3600))).total_seconds())
        self.assertLess(gap, 120,
                        f"the store's clock is {gap}s away from UTC: "
                        f"{lease.ends_at}")

    def test_a_clock_set_back_does_not_free_a_lease(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("ci", "back", "A", (), 3600, None)
        clock.advance(hours=-2)
        self.refuse(ifc.LEASE_NOT_EXPIRED, store.reclaim, lease.lease_id, ())

    def test_a_daylight_saving_fallback_does_not_move_an_expiry(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("ci", "dst", "A", (), 1800, None)
        clock.advance(minutes=29)
        self.refuse(ifc.LEASE_NOT_EXPIRED, store.reclaim, lease.lease_id, ())
        clock.advance(minutes=2)
        self.assertEqual(store.reclaim(lease.lease_id, ()).state, "reclaimed")

    def test_a_time_that_is_not_the_one_format_is_refused(self):
        lease = self.store.acquire("ci", "shape", "A", (), 0, None)
        conn = self.other_connection()
        conn.execute("UPDATE leases SET ends_at='2026-12-21T00:00:00' WHERE id=?",
                     (lease.lease_id,))
        self.refuse(ifc.LEASE_INVALID, self.store.reclaim, lease.lease_id, ())


class Nits(LeaseCase):
    """Round-2 nits: every odd argument is a documented refusal."""

    def test_a_ttl_that_is_not_a_finite_number_is_refused(self):
        for ttl in (float("inf"), float("-inf"), float("nan"), -1, -0.5,
                    True, "60", None, 10 ** 12, lease_store.MAX_TTL_SECONDS + 1):
            with self.subTest(ttl=ttl):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.store.acquire("ci", "ttl", "A", (), ttl, None)
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.store.acquire("ci", "ttl-fine", "A", (), 0.9, None)

    def test_a_slot_ttl_that_is_not_finite_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.store.acquire_slot("l", "s", None, float("inf"))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_pid_outside_the_range_is_refused(self):
        lease = self.store.acquire("ci", "pid", "A", (), 0, None)
        for pid in (0, 2 ** 32, 2 ** 70, -1, 3.7, "12", True):
            with self.subTest(pid=pid):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.store.add_process(lease.lease_id,
                                           ifc.ProcessIdentity(pid, "1"))
                self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_path_object_is_a_refusal_or_a_path(self):
        tree = self.tree("path-object")
        lease = self.store.acquire("worktree", "path-object", "A", (), 300,
                                   self.wt / "path-object")
        self.assertEqual(lease.state, "held")
        self.assertTrue(tree.is_dir())
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.store.acquire("ci", self.wt / "not-a-scope", "A", (), 60, None)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)



class Survivors(LeaseCase):
    """The five mutations a review found alive after round 3."""

    def test_an_ends_at_that_changed_is_not_reclaimed(self):
        """The end time is compared again inside reclaim."""
        lease = self.store.acquire("suite", "ends", "run-1", (), 0, None)
        real = lease_store.LeaseStore._children_alive

        def watcher(store_self, processes):
            other = lease_store.LeaseStore(self.db)
            try:
                other._conn.execute(
                    "UPDATE leases SET ends_at='2099-01-01T00:00:00Z' WHERE id=?",
                    (lease.lease_id,))
            finally:
                other.close()
            return real(store_self, processes)

        lease_store.LeaseStore._children_alive = watcher
        self.addCleanup(setattr, lease_store.LeaseStore, "_children_alive", real)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.store.reclaim(lease.lease_id, ())
        self.assertIn(caught.exception.code,
                      (ifc.LEASE_NOT_HELD, ifc.LEASE_NOT_EXPIRED))
        self.assertEqual(self.held("ends"), [lease.lease_id])

    def test_an_unobservable_descendant_holds(self):
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        lease = self.store.acquire("suite", "unobs", "run-1", (dead,), 0, None)
        mine = os.getpid()
        real_table = lease_store._process_table
        real_running = lease_store._running
        real_created = lease_store.ifc.process_creation_time

        def table():
            # only this one child: on a loaded runner another real process can
            # carry the dead pid as its parent, and its being alive would answer
            # before the unreadable time is reached
            return {mine: dead.pid}

        def running(pid):
            return None if pid == mine else real_running(pid)

        def created(pid):
            return (str(int(dead.created_at) + 10 ** 9) if pid == mine
                    else real_created(pid))

        lease_store._process_table = table
        lease_store._running = running
        lease_store.ifc.process_creation_time = created
        self.addCleanup(setattr, lease_store, "_process_table", real_table)
        self.addCleanup(setattr, lease_store, "_running", real_running)
        self.addCleanup(setattr, lease_store.ifc, "process_creation_time",
                        real_created)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_a_descendant_with_an_unreadable_time_holds(self):
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        lease = self.store.acquire("suite", "notime", "run-1", (dead,), 0, None)
        mine = os.getpid()
        real_table = lease_store._process_table
        real_created = lease_store.ifc.process_creation_time

        def table():
            # only this one child: on a loaded runner another real process can
            # carry the dead pid as its parent, and its being alive would answer
            # before the unreadable time is reached
            return {mine: dead.pid}

        def created(pid):
            return None if pid == mine else real_created(pid)

        lease_store._process_table = table
        lease_store.ifc.process_creation_time = created
        self.addCleanup(setattr, lease_store, "_process_table", real_table)
        self.addCleanup(setattr, lease_store.ifc, "process_creation_time",
                        real_created)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_linked_rows_that_changed_are_not_reclaimed(self):
        """reclaim_slot compares the session's rows again inside its write."""
        clock = Clock()
        store = self.open_store(clock=clock)
        child, live = self.spawn()
        session = store.acquire("session", "sid-s", "run-1", (live,), 300, None)
        slot = store.acquire_slot("s1/a", "sid-s", None, 60)
        clock.advance(minutes=2)
        child.kill()
        child.wait(timeout=120)
        real = lease_store.LeaseStore._refuse_living
        done = []

        def watcher(store_self, recorded, supplied, call):
            if not done:
                done.append(True)
                other = state_schema.open_control(self.db)
                try:
                    other.execute("DELETE FROM lease_processes WHERE lease_id=?",
                                  (session.lease_id,))
                finally:
                    other.close()
            return real(store_self, recorded, supplied, call)

        lease_store.LeaseStore._refuse_living = watcher
        self.addCleanup(setattr, lease_store.LeaseStore, "_refuse_living", real)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.reclaim_slot(slot.slot_id, ())
        self.assertIn(caught.exception.code,
                      (ifc.LEASE_CHILD_UNREADABLE, ifc.LEASE_NOT_HELD))

    def test_liveness_is_public(self):
        child, live = self.spawn()
        self.assertEqual(self.store.liveness(live), "alive")
        child.kill()
        child.wait(timeout=120)
        deadline = time.time() + 20
        while time.time() < deadline and self.store.liveness(live) == "alive":
            time.sleep(0.05)
        self.assertEqual(self.store.liveness(live), "dead")

    def test_a_closed_store_refuses_every_call(self):
        lease = self.store.acquire("suite", "closed", "run-1", (), 300, None)
        slot = self.store.acquire_slot("s1/a", "sid-c", None, 60)
        self.store.close()
        calls = (
            ("acquire", lambda: self.store.acquire("ci", "x", "A", (), 1, None)),
            ("add_process", lambda: self.store.add_process(lease.lease_id,
                                                           ifc.ProcessIdentity(1, "1"))),
            ("release", lambda: self.store.release(lease.lease_id, "run-1")),
            ("release_overdue", lambda: self.store.release_overdue(lease.lease_id,
                                                                   "lead", "x", ())),
            ("reclaim", lambda: self.store.reclaim(lease.lease_id, ())),
            ("held", lambda: self.store.held()),
            ("overdue", lambda: self.store.overdue()),
            ("acquire_slot", lambda: self.store.acquire_slot("l", "s", None, 1)),
            ("release_slot", lambda: self.store.release_slot(slot.slot_id, "sid-c")),
            ("held_slots", lambda: self.store.held_slots()),
            ("reclaim_slot", lambda: self.store.reclaim_slot(slot.slot_id, ())),
            ("slot_link", lambda: self.store.slot_link(slot.slot_id)),
            ("liveness", lambda: self.store.liveness(ifc.ProcessIdentity(1, "1"))),
        )
        for name, call in calls:
            with self.subTest(call=name):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    call()
                self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)



class Corrected(LeaseCase):
    """Should-fix 3 and 5: a row without a time, and a session under a new lease."""

    def test_add_process_corrects_a_row_without_a_creation_time(self):
        child, live = self.spawn()
        lease = self.store.acquire("suite", "nullrow", "run-1",
                                   (ifc.ProcessIdentity(live.pid, None),), 0,
                                   None)
        updated = self.store.add_process(lease.lease_id, live)
        self.assertEqual(updated.processes[0].created_at, live.created_at)

    def test_a_row_whose_pid_is_gone_does_not_hold(self):
        child, live = self.spawn()
        child.kill()
        child.wait(timeout=120)
        lease = self.store.acquire("suite", "gone", "run-1",
                                   (ifc.ProcessIdentity(live.pid, None),), 0,
                                   None)
        deadline = time.time() + 20
        while time.time() < deadline and lease_store._running(live.pid) is True:
            time.sleep(0.05)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")

    def test_a_slot_whose_session_lives_under_a_newer_lease_is_held(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        child, live = self.spawn()
        old = store.acquire("session", "sid-new", "run-1", (), 300, None)
        slot = store.acquire_slot("s1/a", "sid-new", None, 60)
        store.release(old.lease_id, "run-1")
        store.acquire("session", "sid-new", "run-2", (live,), 300, None)
        clock.advance(minutes=2)
        self.refuse(ifc.LEASE_CHILD_ALIVE, store.reclaim_slot, slot.slot_id, ())

    def test_a_linked_lease_without_processes_is_no_evidence(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        session = store.acquire("session", "sid-empty", "run-1", (), 300, None)
        slot = store.acquire_slot("s1/a", "sid-empty", None, 60)
        clock.advance(minutes=2)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, store.reclaim_slot,
                    slot.slot_id, ())

    def test_a_slot_link_must_be_a_session_lease(self):
        lease = self.store.acquire("suite", "not-a-session", "run-1", (), 300,
                                   None)
        self.refuse(ifc.ARGUMENT_MISSING, self.store.acquire_slot,
                    "s1/a", "sid-x", None, 60, lease_id=lease.lease_id)



class Inside(LeaseCase):
    """Should-fix 4: the facts acquire and release_overdue depend on are read again."""

    def test_acquire_refuses_a_parent_that_became_a_link(self):
        group = self.wt / "grp4"
        tree = group / "x"
        tree.mkdir(parents=True)
        outside = self.tmp / "ov4"
        (outside / "x").mkdir(parents=True)
        real = lease_store.LeaseStore._other_folders
        done = []

        def watcher(store_self, key, scope=None, kind=None, owner=None,
                    exclude=None, conn=None):
            if not done and store_self is self.store:
                done.append(True)
                import shutil as sh
                sh.move(str(group), str(self.tmp / "parked4"))
                base_junction(group, outside)
            return real(store_self, key, scope=scope, kind=kind,
                        owner=owner, exclude=exclude, conn=conn)

        lease_store.LeaseStore._other_folders = watcher
        self.addCleanup(setattr, lease_store.LeaseStore, "_other_folders", real)
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", "lane-link4", "A", (), 300, str(tree))
        self.assertTrue((outside / "x").is_dir())

    def test_release_overdue_refuses_a_changed_end_time(self):
        lease = self.store.acquire("suite", "ends2", "run-1", (), 0, None)
        real = lease_store.LeaseStore._leftover
        done = []

        def watcher(store_self, row):
            if not done:
                done.append(True)
                other = state_schema.open_control(self.db)
                try:
                    other.execute("UPDATE leases SET ends_at="
                                  "'2099-01-01T00:00:00Z' WHERE id=?",
                                  (lease.lease_id,))
                finally:
                    other.close()
            return real(store_self, row)

        lease_store.LeaseStore._leftover = watcher
        self.addCleanup(setattr, lease_store.LeaseStore, "_leftover", real)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release_overdue,
                    lease.lease_id, "lead-1", "past", ())


def base_junction(link, target):
    import _winapi
    _winapi.CreateJunction(str(target), str(link))



class Aliases(LeaseCase):
    """B2: a path given as a scope goes through the tmp_dir checks."""

    def test_a_junction_parent_in_a_scope_is_refused(self):
        if os.name != "nt":
            self.fail("junctions are NTFS")
        real = self.wt / "real"
        (real / "x").mkdir(parents=True)
        base_junction(self.wt / "j", real)
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", str(self.wt / "j" / "x"), "A", (), 99, None)
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "suite", str(self.wt / "j" / "x"), "A", (), 99, None)

    def test_a_substituted_drive_in_a_scope_is_refused(self):
        if os.name != "nt":
            self.fail("subst is a Windows device map")
        import string
        letter = next((c for c in "QYZXWVU" if not os.path.exists(c + ":\\")),
                      None)
        if letter is None:
            self.fail("no free drive letter for the subst fixture")
        drive = letter + ":"
        subprocess.run(["subst", drive, str(self.wt)], check=True,
                       capture_output=True)
        self.addCleanup(subprocess.run, ["subst", drive, "/d"],
                        capture_output=True)
        (self.wt / "sub").mkdir(exist_ok=True)
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", drive + "\\sub", "A", (), 99, None)
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "suite", drive + "\\sub", "A", (), 99, None)

    def test_two_suite_scopes_of_one_folder_are_one_holder(self):
        folder = self.wt / "suite-scope"
        folder.mkdir()
        self.store.acquire("suite", str(folder), "A", (), 99, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", str(folder).upper() + "\\", "B", (), 99, None)


class Nesting(LeaseCase):
    """C1: same kind never overlaps; different kinds may, under one owner."""

    def test_two_worktrees_never_overlap(self):
        parent = self.wt / "nest"
        child = parent / "child"
        child.mkdir(parents=True)
        self.store.acquire("worktree", "outer", "lane-a", (), 99, str(parent))
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "worktree", "inner", "lane-a", (), 99, str(child))

    def test_a_lane_s_own_suite_run_may_live_in_its_worktree(self):
        tree = self.wt / "lane-own"
        (tree / "tmp").mkdir(parents=True)
        self.store.acquire("worktree", "lane-own", "lane-1", (), 99, str(tree))
        own = self.store.acquire("suite", "run-1", "lane-1", (), 99,
                                 str(tree / "tmp"))
        self.assertEqual(own.state, "held")
        inside = self.store.acquire("session", "sid-1", "lane-1", (), 99,
                                    str(tree / "sessions"))
        self.assertEqual(inside.state, "held")

    def test_another_owner_s_folder_inside_the_tree_is_refused(self):
        tree = self.wt / "lane-theirs"
        (tree / "tmp").mkdir(parents=True)
        self.store.acquire("worktree", "lane-theirs", "lane-1", (), 99, str(tree))
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "suite", "run-2", "lane-2", (), 99, str(tree / "tmp"))


class Case(LeaseCase):
    """C2: lower(), not casefold(); the stored spelling keeps the caller's case."""

    def test_sharp_s_and_double_s_are_different_folders(self):
        one = self.wt / "stra\u00dfe"
        other = self.wt / "strasse"
        one.mkdir()
        other.mkdir()
        first = self.store.acquire("worktree", "one", "A", (), 99, str(one))
        second = self.store.acquire("worktree", "two", "A", (), 99, str(other))
        self.assertNotEqual(first.tmp_dir.lower(), second.tmp_dir.lower())
        self.assertIn("stra\u00dfe", first.tmp_dir.lower())

    def test_a_verbatim_name_with_a_trailing_dot_is_refused(self):
        if os.name != "nt":
            self.fail("verbatim names are a Windows form")
        folder = self.wt / "dot"
        folder.mkdir()
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", "dot", "A", (), 99,
                    "\\\\?\\" + str(self.wt) + "\\dot.")

    def test_the_stored_spelling_keeps_the_callers_case(self):
        folder = self.wt / "CaseKept"
        folder.mkdir()
        lease = self.store.acquire("worktree", "case", "A", (), 99, str(folder))
        self.assertIn("CaseKept", lease.tmp_dir)


class Correct(LeaseCase):
    """C3: a correction must match the running process."""

    def test_a_wrong_time_is_not_stored(self):
        child, live = self.spawn()
        lease = self.store.acquire("suite", "wrong", "run-1",
                                   (ifc.ProcessIdentity(live.pid, None),), 0,
                                   None)
        self.refuse(ifc.LEASE_INVALID, self.store.add_process, lease.lease_id,
                    ifc.ProcessIdentity(live.pid, "5"))
        self.assertEqual(self.store.add_process(
            lease.lease_id, live).processes[0].created_at, live.created_at)


class SlotEvidence(LeaseCase):
    """C5: the slot's named link is evidence, and its rows are compared."""

    def test_a_named_link_that_is_alive_holds_the_slot(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        child, live = self.spawn()
        own = store.acquire("session", "sid-own", "run-1", (dead,), 300, None)
        named = store.acquire("session", "sid-named", "run-1", (live,), 300,
                              None)
        slot = store.acquire_slot("s1/a", "sid-own", None, 60,
                                  lease_id=named.lease_id)
        clock.advance(minutes=2)
        self.refuse(ifc.LEASE_CHILD_ALIVE, store.reclaim_slot, slot.slot_id, ())
        self.assertTrue(own.lease_id)

    def test_the_link_is_compared_again_inside_the_write(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        live_child, live = self.spawn()
        quiet = store.acquire("session", "sid-quiet", "run-1", (dead,), 300,
                              None)
        noisy = store.acquire("session", "sid-noisy", "run-1", (live,), 300,
                              None)
        slot = store.acquire_slot("s1/a", "sid-quiet", None, 60,
                                  lease_id=quiet.lease_id)
        clock.advance(minutes=2)
        real = lease_store.LeaseStore._refuse_living
        done = []

        def watcher(store_self, recorded, supplied, call):
            if not done:
                done.append(True)
                # the slot's link moves to a session that is alive
                other = state_schema.open_control(self.db)
                try:
                    other.execute("UPDATE slot_leases SET lease_id=? WHERE id=?",
                                  (noisy.lease_id, slot.slot_id))
                finally:
                    other.close()
            return real(store_self, recorded, supplied, call)

        lease_store.LeaseStore._refuse_living = watcher
        self.addCleanup(setattr, lease_store.LeaseStore, "_refuse_living", real)
        self.refuse(ifc.LEASE_CHILD_ALIVE, store.reclaim_slot, slot.slot_id, ())



class Doubt(LeaseCase):
    """Item 2: a held lease without process rows makes the answer unreadable."""

    def test_a_held_session_lease_without_rows_is_doubt(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        gone, dead = self.spawn()
        gone.kill()
        gone.wait(timeout=120)
        old = store.acquire("session", "sid-doubt", "run-1", (dead,), 300, None)
        slot = store.acquire_slot("s1/a", "sid-doubt", None, 60,
                                  lease_id=old.lease_id)
        store.release(old.lease_id, "run-1")        # the linked lease is released
        kid, live = self.spawn()
        store.acquire("session", "sid-doubt", "run-2", (), 300,
                      None)                          # held, and without rows
        clock.advance(minutes=2)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, store.reclaim_slot,
                    slot.slot_id, ())


class ParentAlias(LeaseCase):
    """Item 1: the alias check walks up to the nearest existing parent."""

    def leaf_cases(self, build):
        """A leaf that does not exist yet: the alias spelling is refused, the
        real one is taken — in both orders, for every kind."""
        alias_root, real_root = build()
        for kind in ("worktree", "suite", "session"):
            with self.subTest(kind=kind, order="alias first"):
                self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                            kind, "a-" + kind, "A", (), 99,
                            str(alias_root / "new"))
                self.assertEqual(self.store.acquire(
                    kind, "b-" + kind, "A", (), 99,
                    str(real_root / "new")).state, "held")
            with self.subTest(kind=kind, order="real first"):
                self.assertEqual(self.store.acquire(
                    kind, "c-" + kind, "B", (), 99,
                    str(real_root / "new2")).state, "held")
                self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                            kind, "d-" + kind, "B", (), 99,
                            str(alias_root / "new2"))

    def test_a_new_leaf_below_a_junction_is_refused(self):
        real = self.wt / "par-real"
        real.mkdir()
        base_junction(self.wt / "par-j", real)
        self.leaf_cases(lambda: (self.wt / "par-j", real))

    def test_a_new_leaf_below_a_subst_drive_is_refused(self):
        if os.name != "nt":
            self.fail("subst is a Windows device map")
        letter = next((c for c in "QYZXWVU" if not os.path.exists(c + ":\\")),
                      None)
        if letter is None:
            self.fail("no free drive letter for the subst fixture")
        drive = letter + ":"
        target = self.wt / "par-subst"
        target.mkdir()
        subprocess.run(["subst", drive, str(target)], check=True,
                       capture_output=True)
        self.addCleanup(subprocess.run, ["subst", drive, "/d"],
                        capture_output=True)
        self.leaf_cases(lambda: (type(self.wt)(drive), target))

    def test_the_same_leaf_as_a_scope_is_refused(self):
        real = self.wt / "scope-real"
        real.mkdir()
        base_junction(self.wt / "scope-j", real)
        for kind in ("worktree", "suite", "session"):
            with self.subTest(kind=kind):
                self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                            kind, str(self.wt / "scope-j" / "x"), "A", (), 99,
                            None)
                self.assertEqual(self.store.acquire(
                    kind, str(real / "x"), "A", (), 99, None).state, "held")

    def test_a_trailing_dot_on_an_existing_folder_is_not_an_alias(self):
        folder = self.wt / "plain"
        folder.mkdir()
        lease = self.store.acquire("worktree", "plain", "A", (), 99,
                                   str(folder) + ".")
        self.assertEqual(lease.state, "held")

    def test_a_blank_owner_is_refused(self):
        for owner in ("", "   ", "\t"):
            with self.subTest(owner=owner):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.store.acquire("ci", "blank", owner, (), 60, None)
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Contract(LeaseCase):
    """The frozen contract suite, `implemented` mode, on this implementation."""

    def test_the_lease_store_passes_the_contract_suite(self):
        def factory():
            path = Path(tempfile.mkdtemp(prefix="lease-contract-"))
            self.addCleanup(force_remove, path)
            root = path / "harness"
            for folder in (root / "wt", root / "cache"):
                folder.mkdir(parents=True)
            environ = dict(os.environ, BVH_ROOT=str(root),
                           BVH_PATH_HARNESS_ROOT=str(root),
                           BVH_PATH_WT=str(root / "wt"),
                           BVH_PATH_CACHE=str(root / "cache"))
            store = lease_store.LeaseStore(path / "control.db", create=True,
                                           environ=environ)
            self.addCleanup(store.close)
            return store

        contract_suite.check_interface(self, "LeaseStore", factory(),
                                       expect="implemented", factory=factory)


if __name__ == "__main__":
    unittest.main()
