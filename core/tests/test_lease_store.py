#!/usr/bin/env python3
"""core/lease_store.py: run leases, slot leases and the one remote-write holder.

STO-2 (plan rows 55, 61 and the 5.1 STO-2 row), the slot rows GOV-6 counts
(4.3 S2) and the lead's ruling on unsaved work (round 2). Every store is a
`control.db` this test creates under a temporary directory whose `wt`, `cache`
and `harness` roots are pointed at it; nothing touches a real governor root,
this machine's running loop or the network. Every deletion test works only
inside the temporary tree it created.

The process identities are real Windows processes this test spawns (4.3a item
6), so liveness, a reused pid, a descendant and a dead tree are observed; the
two states a real process cannot be put in (a creation time that cannot be read
for a *running* pid, and an unobservable one) are reached through pid 4 (the
System process) and through a recorded identity of the wrong shape.

Run: python -m unittest core.tests.test_lease_store -v
"""
import ctypes
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import paths  # noqa: E402
import state_schema  # noqa: E402
import sweeper  # noqa: E402

SLEEPER = "import time; time.sleep(120)"
ENV_KEYS = ("BVH_PATH_WT", "BVH_PATH_CACHE", "BVH_ROOT", "BVH_PATH_HARNESS_ROOT")
GIT = shutil.which("git")


def force_remove(path):
    """Remove a temporary tree; a locked file is not a test failure."""
    try:
        shutil.rmtree(str(path), ignore_errors=False)
    except OSError:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "rd", "/s", "/q",
                            sweeper.extended_path(path)], capture_output=True)
        else:
            shutil.rmtree(str(path), ignore_errors=True)


def short_path(path):
    """The 8.3 spelling of an existing path, or None when the volume has none."""
    if os.name != "nt":
        return None
    buffer = ctypes.create_unicode_buffer(1024)
    length = ctypes.windll.kernel32.GetShortPathNameW(
        ctypes.c_wchar_p(str(path)), buffer, len(buffer))
    return buffer.value if length and buffer.value else None


def rollback(connection):
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def make_writable(*paths):
    for path in paths:
        try:
            if os.path.exists(str(path)):
                os.chmod(str(path), 0o666)
        except OSError:
            pass


def junction(link, target):
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


def git(*args, cwd=None):
    """A git call for the fixtures, with an identity so a commit can be made."""
    return subprocess.run([GIT or "git", "-c", "user.name=t", "-c",
                           "user.email=t@t", "-c", "core.hooksPath=" +
                           os.devnull, "-c", "commit.gpgsign=false",
                           *args], cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True, timeout=120)


class Clock:
    """The injected clock: a fixed UTC start, moved by the test."""

    def __init__(self, start=(2026, 12, 21, 0, 0, 0)):
        self.now = datetime(*start, tzinfo=timezone.utc)

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, minutes=0, hours=0):
        self.now += timedelta(minutes=minutes, hours=hours)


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

    def open_store(self, create=True, clock=None, git_exe=None):
        options = {"create": create, "clock": clock}
        if git_exe is not None:
            options["git_exe"] = git_exe
        store = lease_store.LeaseStore(self.db, **options)
        self.addCleanup(store.close)
        return store

    def tree(self, name="lane", files=("a.txt", "sub/b.txt")):
        path = self.wt / name
        for relative in files:
            spot = path / relative
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text("x" * 32, encoding="utf-8")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def spawn(self, code=SLEEPER):
        """A real child process, and the identity Windows gives it."""
        child = subprocess.Popen([sys.executable, "-c", code])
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


class RemoteWrite(LeaseCase):
    """sto-2-second-remote-write-lease-refused (4.3 S2; 5 #61; 5.1 SoT I4)."""

    def test_a_second_holder_is_refused(self):
        first = self.store.acquire_remote_write("example/repo", "run-1",
                                                (ifc.ProcessIdentity(4242, "7"),),
                                                300)
        self.assertEqual(first.kind, "remote_write")
        self.assertEqual(first.state, "held")
        for spelling in ("Example/Repo", "EXAMPLE/REPO", "example/repo/",
                         "example/repo.git", "https://github.com/example/repo",
                         "git@github.com:example/repo.git", " example/repo "):
            with self.subTest(spelling=spelling):
                self.refuse(ifc.LEASE_HELD, self.store.acquire_remote_write,
                            spelling, "run-2", (), 300)
        # the scope is written as owner/name, and held() reads it the same way
        self.assertEqual(self.held("Example/Repo"), [first.lease_id])
        released = self.store.release(first.lease_id, "run-1")
        self.assertEqual(released.state, "released")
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


class Suite(LeaseCase):
    """sto-2-two-runs-one-lease (5.1 STO-2 row): one lease under a real race."""

    RACE = r"""
import os, sys, time
sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import lease_store
store = lease_store.LeaseStore(sys.argv[2])
print("ready", flush=True)
deadline = time.time() + 120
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
        for number in range(6):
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
            child.wait(timeout=180)
            child.stdout.close()
            child.stderr.close()
        held = [one for one in outcomes if one.startswith("held:")]
        refused = [one for one in outcomes if one == "refused:lease_held"]
        self.assertEqual(len(held), 1,
                         f"one run must get the lease; outcomes {outcomes}")
        self.assertEqual(len(refused), 5,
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
    """sto-2-expired-lease-living-child-held (5.1 STO-2 row)."""

    def test_a_living_or_unreadable_child_holds(self):
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-live", "run-1", (live,), 0,
                                   None)
        self.assertEqual(lease.state, "held")
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id, ())
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id,
                    (live,))
        other = self.store.acquire("worktree", "lane-unreadable", "run-1", (), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    other.lease_id, (ifc.ProcessIdentity(child.pid, None),))
        child.kill()
        child.wait(timeout=120)
        reclaimed = self.store.reclaim(lease.lease_id, ())
        self.assertEqual(reclaimed.state, "reclaimed")
        self.assertEqual(self.held("lane-live"), [])

    def test_a_living_descendant_holds(self):
        """Should-fix 1: a grandchild outlives the recorded parent."""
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
        self.assertIsNotNone(created)
        lease = self.store.acquire("worktree", "lane-tree", "run-1",
                                   (ifc.ProcessIdentity(parent.pid, created),),
                                   0, None)
        error = self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                            lease.lease_id, ())
        self.assertIn(str(grandchild), error.detail)
        self.kill_pid(grandchild)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")

    @staticmethod
    def kill_pid(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass

    def test_a_creation_time_of_the_wrong_shape_holds_a_running_pid(self):
        """Should-fix 2: malformed creation time for a running pid = unreadable."""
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

    def test_an_unobservable_process_is_held(self):
        """Should-fix 2: a process this login cannot observe never frees a lease.

        On a login without the read right pid 4 is *unreadable*; on an elevated
        one (the CI runner) the System process is observable and its tree is
        alive. Both answers hold the lease, and both are what the caller gets:
        the assertion is the refusal, not the route to it.
        """
        lease = self.store.acquire("worktree", "lane-system", "run-1", (), 0, None)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.store.reclaim(lease.lease_id, (ifc.ProcessIdentity(4, "1"),))
        self.assertIn(caught.exception.code,
                      (ifc.LEASE_CHILD_UNREADABLE, ifc.LEASE_CHILD_ALIVE),
                      caught.exception.detail)
        self.assertEqual(self.held("lane-system"), [lease.lease_id])

    def test_an_error_reading_a_process_is_unreadable(self):
        """Should-fix 2: only "no such process" is dead; any other error holds."""
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-error", "run-1", (live,), 0,
                                   None)
        saved = lease_store._running
        lease_store._running = lambda pid: None
        self.addCleanup(setattr, lease_store, "_running", saved)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_a_running_pid_whose_creation_time_cannot_be_read_is_held(self):
        """Should-fix 2: a read that fails is unreadable, never dead.

        No real process can be put in this state on demand, so the read itself
        is made to fail for one call; everything else is the shipped code.
        """
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-noread", "run-1", (live,),
                                   0, None)
        saved = lease_store.ifc.process_creation_time
        lease_store.ifc.process_creation_time = lambda pid: None
        self.addCleanup(setattr, lease_store.ifc, "process_creation_time", saved)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    lease.lease_id, ())

    def test_an_unexpired_lease_is_not_reclaimed(self):
        lease = self.store.acquire("worktree", "lane-young", "run-1", (), 600,
                                   None)
        self.refuse(ifc.LEASE_NOT_EXPIRED, self.store.reclaim, lease.lease_id,
                    ())
        self.refuse(ifc.LEASE_NOT_EXPIRED, self.store.release_overdue,
                    lease.lease_id, "lead-1", "cleanup", ())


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
        self.assertEqual(self.store.reclaim(stale.lease_id, ()).state, "reclaimed")
        supplied = self.store.acquire("worktree", "lane-supplied", "run-1", (), 0,
                                      None)
        self.assertEqual(self.store.reclaim(supplied.lease_id, (reused,)).state,
                         "reclaimed")

    def test_add_process_never_re_identifies_a_living_process(self):
        """Should-fix 3."""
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


class Page(LeaseCase):
    """sto-2-lease-past-end-pages (5.1 STO-2 row R24; the S7a leg delivers it)."""

    def test_a_lease_past_its_end_pages_after_fifteen_minutes(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("worktree", "lane-old", "run-1", (), 300, None)
        clock.advance(minutes=9)      # 5 min lease, 4 min past its end
        self.assertEqual(store.overdue(), [],
                         "a lease inside the grace must not page")
        clock.advance(minutes=6)      # 10 min past its end
        self.assertEqual(store.overdue(), [])
        clock.advance(minutes=5)      # exactly 15 min: not yet after it
        self.assertEqual(store.overdue(), [])
        clock.advance(minutes=4)      # 19 min past its end
        rows = store.overdue()
        self.assertEqual(len(rows), 1, f"one overdue lease pages once: {rows}")
        page = rows[0]
        self.assertEqual(page["lease_id"], lease.lease_id)
        self.assertEqual(page["kind"], "worktree")
        self.assertEqual(page["scope"], "lane-old")
        self.assertEqual(page["page"], "lease_overdue")
        self.assertGreaterEqual(page["overdue_seconds"], 19 * 60)
        store.release(lease.lease_id, "run-1")
        self.assertEqual(store.overdue(), [])

    def test_a_released_lease_never_pages(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("worktree", "lane-done", "run-1", (), 300, None)
        store.release(lease.lease_id, "run-1")
        clock.advance(hours=2)
        self.assertEqual(store.overdue(), [])

    def test_one_unreadable_row_is_reported_and_hides_no_other(self):
        """Should-fix 11."""
        clock = Clock()
        store = self.open_store(clock=clock)
        good = store.acquire("ci", "good", "run-1", (), 300, None)
        bad = store.acquire("ci", "bad", "run-1", (), 300, None)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE leases SET ends_at='2026-12-21T00:00:00' WHERE id=?",
                     (bad.lease_id,))
        clock.advance(minutes=30)
        rows = {row["lease_id"]: row for row in store.overdue()}
        self.assertEqual(set(rows), {good.lease_id, bad.lease_id})
        self.assertEqual(rows[bad.lease_id]["page"], "lease_unreadable")
        self.assertIsNone(rows[bad.lease_id]["overdue_seconds"])
        self.assertIn("not", rows[bad.lease_id]["detail"])
        self.assertEqual(rows[good.lease_id]["page"], "lease_overdue")
        # the whole row is refused by the calls that need its time, and named
        self.refuse(ifc.LEASE_INVALID, store.reclaim, bad.lease_id, ())


class Close(LeaseCase):
    """sto-2-leftover-worktree-fails-close (5 #55) and the close's path rule."""

    def test_a_leftover_worktree_fails_close(self):
        tree = self.tree("lane-a")
        lease = self.store.acquire("worktree", "lane-a", "run-1", (), 300,
                                   str(tree))
        handle = open(str(tree / "a.txt"), "rb")
        try:
            error = self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                                lease.lease_id, "run-1")
            self.assertIn("moved", (error.detail or "").lower())
        finally:
            handle.close()
        self.assertEqual(self.held("lane-a"), [lease.lease_id],
                         "a failed close leaves the lease held")
        self.assertTrue(tree.exists(), "a failed close removed part of a tree")
        self.assertEqual((tree / "a.txt").read_text(encoding="utf-8"), "x" * 32,
                         "a failed close destroyed a file")
        closed = self.store.close_worktree(lease.lease_id, "run-1")
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists(), "a completed close leaves no worktree")

    def test_an_empty_folder_held_by_a_process_fails_close(self):
        """B3: the test is that the path exists, not that the listing is empty."""
        tree = self.tree("lane-cwd", files=("only.txt",))
        child = subprocess.Popen([sys.executable, "-c", SLEEPER], cwd=str(tree))
        self.addCleanup(self.reap_child, child)
        created = ifc.process_creation_time(child.pid)
        lease = self.store.acquire("worktree", "lane-cwd", "run-1", (), 300,
                                   str(tree))
        # not recorded on the lease: the folder is what refuses the move
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "run-1")
        self.assertTrue(tree.exists(), "a folder in use is still on disk")
        self.assertEqual(self.held("lane-cwd"), [lease.lease_id])
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "run-1").state, "released")
        self.assertIsNotNone(created)

    @staticmethod
    def reap_child(child):
        if child.poll() is None:
            child.kill()
        try:
            child.wait(timeout=60)
        except subprocess.TimeoutExpired:  # pragma: no cover
            pass

    def test_a_junction_is_removed_as_a_link(self):
        if os.name != "nt":
            self.fail("junctions are NTFS; the delete path of 3.4 is Windows-only")
        outside = self.wt / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        (outside / "big.bin").write_bytes(b"0" * 1000000)
        tree = self.tree("lane-b", files=("own.txt",))
        junction(tree / "link", outside)
        measured, failures = sweeper.usage_bytes(tree)
        self.assertEqual(failures, 0)
        self.assertLess(measured, 100000,
                        "the measurement followed the junction into its target")
        lease = self.store.acquire("worktree", "lane-b", "run-1", (), 300,
                                   str(tree))
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "run-1").state, "released")
        self.assertFalse(tree.exists())
        self.assertTrue((outside / "keep.txt").is_file(),
                        "close deleted through the junction")
        self.assertTrue((outside / "big.bin").is_file())

    def test_a_link_in_a_middle_component_is_refused(self):
        """B2: the check must see a junction above the tree, not only at it."""
        if os.name != "nt":
            self.fail("junctions are NTFS")
        victim = self.tree("victim", files=("sub/keep.txt",))
        holder = self.wt / "mine"
        holder.mkdir()
        junction(holder / "j", victim)
        tree = holder / "j" / "sub"
        lease = self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                            "worktree", "lane-mj", "run-1", (), 300, str(tree))
        self.assertIn("link", (lease.detail or "").lower())
        self.assertTrue((victim / "sub" / "keep.txt").is_file())
        self.assertEqual(self.held("lane-mj"), [])

    def test_a_parent_swapped_for_a_link_before_the_close_is_refused(self):
        """B2: the tree was leased honestly, then its parent became a junction."""
        if os.name != "nt":
            self.fail("junctions are NTFS")
        group = self.wt / "grp"
        tree = group / "x"
        tree.mkdir(parents=True)
        (tree / "keep.txt").write_text("k", encoding="utf-8")
        lease = self.store.acquire("worktree", "lane-ps", "run-1", (), 300,
                                   str(tree))
        outside = self.tmp / "ov"
        (outside / "x").mkdir(parents=True)
        (outside / "x" / "keep.txt").write_text("outside", encoding="utf-8")
        shutil.move(str(group), str(self.tmp / "parked"))
        junction(group, outside)
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree, lease.lease_id,
                    "run-1")
        self.assertTrue((outside / "x" / "keep.txt").is_file(),
                        "close removed a tree through a swapped parent")
        self.assertEqual(self.held("lane-ps"), [lease.lease_id])

    def test_the_root_itself_is_refused(self):
        """B1: the class root is not a tree, and closing it must not delete it."""
        other = self.tree("other", files=("a.txt",))
        lease = self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                            "worktree", "root", "run-1", (), 300, str(self.wt))
        self.assertTrue(self.wt.is_dir())
        self.assertTrue(other.is_dir())
        self.assertIn("root", (lease.detail or "").lower())

    def test_a_close_refuses_while_a_recorded_child_lives(self):
        """Should-fix 4."""
        tree = self.tree("lane-live", files=("a.txt",))
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-live", "A", (live,), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.close_worktree,
                    lease.lease_id, "A")
        self.assertTrue((tree / "a.txt").is_file())
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")

    def test_a_non_owner_cannot_close(self):
        tree = self.tree("lane-other", files=("a.txt",))
        lease = self.store.acquire("worktree", "lane-other", "A", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "B")
        self.assertTrue((tree / "a.txt").is_file())
        self.assertEqual(self.held("lane-other"), [lease.lease_id])

    def test_a_class_root_that_is_not_sweepable_is_refused(self):
        """The close's root goes through the sweeper's own guard."""
        cloud = self.tmp / "OneDrive-synced" / "wt"
        tree = cloud / "lane"
        tree.mkdir(parents=True)
        (tree / "a.txt").write_text("x", encoding="utf-8")
        saved = os.environ.get("BVH_PATH_WT")
        os.environ["BVH_PATH_WT"] = str(cloud)
        self.addCleanup(lambda: os.environ.__setitem__("BVH_PATH_WT", saved)
                        if saved is not None
                        else os.environ.pop("BVH_PATH_WT", None))
        error = self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                            "worktree", "lane", "A", (), 300, str(tree))
        self.assertIn("cloud_synced", error.detail)
        self.assertTrue((tree / "a.txt").is_file())

    def test_a_path_outside_the_worktree_root_is_refused(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep.txt").write_text("keep", encoding="utf-8")
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", "lane-c", "run-1", (), 300, str(elsewhere))
        self.assertTrue((elsewhere / "keep.txt").is_file())
        other_class = self.cache / "lane-d"
        other_class.mkdir()
        (other_class / "keep.txt").write_text("keep", encoding="utf-8")
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", "lane-d", "run-1", (), 300, str(other_class))
        self.assertTrue((other_class / "keep.txt").is_file())

    def test_a_lease_without_a_recorded_path_closes(self):
        lease = self.store.acquire("worktree", "lane-n", "run-1", (), 300, None)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "run-1").state, "released")

    def test_a_suite_lease_with_a_run_own_temp_dir_is_released(self):
        """B4: the leftover rule is a worktree's; another kind has no tree here."""
        run_tmp = self.root / "sessions" / "s1" / "tmp"
        run_tmp.mkdir(parents=True)
        (run_tmp / "out.txt").write_text("r", encoding="utf-8")
        lease = self.store.acquire("suite", "run", "run-1", (), 0, str(run_tmp))
        self.assertEqual(self.store.release(lease.lease_id, "run-1").state,
                         "released")
        other = self.store.acquire("suite", "run-2", "run-1", (), 0, str(run_tmp))
        self.assertEqual(self.store.reclaim(other.lease_id, ()).state,
                         "reclaimed")
        third = self.store.acquire("suite", "run-3", "run-1", (), 0, str(run_tmp))
        self.assertEqual(self.store.close_worktree(third.lease_id,
                                                   "run-1").state, "released")
        self.assertTrue((run_tmp / "out.txt").is_file(),
                        "a run-own temp dir is not a worktree to delete")

    def test_read_only_files_are_deleted(self):
        """B4: a checkout's git objects are read-only, and must not stick."""
        tree = self.tree("lane-ro", files=("a.txt", "objects/pack.pack"))
        os.chmod(str(tree / "a.txt"), 0o444)
        os.chmod(str(tree / "objects" / "pack.pack"), 0o444)
        self.addCleanup(make_writable,
                        tree / "a.txt", tree / "objects" / "pack.pack")
        lease = self.store.acquire("worktree", "lane-ro", "run-1", (), 300,
                                   str(tree))
        closed = self.store.close_worktree(lease.lease_id, "run-1")
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists(), "a read-only tree was not removed")
        self.assertIsNone(closed.note)

    def test_a_close_that_fails_destroys_nothing(self):
        """B4: a handle on one file leaves every other file untouched."""
        tree = self.tree("lane-part",
                         files=("a.txt", "b.txt", "z.txt", "deep/y.txt"))
        handle = open(str(tree / "z.txt"), "rb")
        self.addCleanup(handle.close)
        lease = self.store.acquire("worktree", "lane-part", "run-1", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "run-1")
        for relative in ("a.txt", "b.txt", "z.txt", "deep/y.txt"):
            self.assertTrue((tree / relative).exists(), relative)


class Leftover(LeaseCase):
    """A worktree on disk is not released or reclaimed behind the close."""

    def test_release_refuses_a_worktree_still_on_disk(self):
        tree = self.tree("lane-r", files=("a.txt",))
        lease = self.store.acquire("worktree", "lane-r", "run-1", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-1")
        self.assertEqual(len(self.held("lane-r")), 1)
        self.store.close_worktree(lease.lease_id, "run-1")
        self.assertFalse(tree.exists())

    def test_reclaim_refuses_a_worktree_still_on_disk(self):
        tree = self.tree("lane-q", files=("a.txt",))
        lease = self.store.acquire("worktree", "lane-q", "run-1", (), 0,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.reclaim, lease.lease_id, ())
        self.store.close_worktree(lease.lease_id, "run-1")

    def test_release_refuses_an_empty_worktree(self):
        """B3: the test is that the path exists, not that the listing is empty."""
        tree = self.wt / "lane-empty"
        tree.mkdir()
        lease = self.store.acquire("worktree", "lane-empty", "run-1", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-1")
        self.assertTrue(tree.is_dir())
        self.store.close_worktree(lease.lease_id, "run-1")

    def test_the_leads_release_overdue_always_frees_and_records(self):
        """B4: no lease is unfreeable, and the leftover is recorded, not deleted."""
        tree = self.tree("lane-lead", files=("a.txt",))
        lease = self.store.acquire("worktree", "lane-lead", "run-1",
                                   (ifc.ProcessIdentity(4242, "1"),), 0,
                                   str(tree))
        released = self.store.release_overdue(lease.lease_id, "lead-1",
                                              "past its end", ())
        self.assertEqual(released.state, "released")
        self.assertEqual(released.release_owner_id, "lead-1")
        self.assertIn("leftover at release", released.note or "")
        self.assertTrue((tree / "a.txt").is_file(),
                        "the lead's release must not delete the tree")
        self.assertEqual(self.held("lane-lead"), [])

    def test_someone_elses_lease_is_not_released(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-2")
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, "no-such-lease",
                    "run-1")
        self.assertEqual(self.store.release(lease.lease_id, "run-1").state,
                         "released")

    def test_release_overdue_keeps_the_recorded_processes(self):
        """Should-fix 5: the lead's release adds evidence, never replaces it."""
        child, live = self.spawn()
        lease = self.store.acquire("suite", "ev", "run-1", (live,), 0, None)
        released = self.store.release_overdue(lease.lease_id, "lead-1", "x",
                                              (ifc.ProcessIdentity(4242, "1"),))
        recorded = {(one.pid, one.created_at) for one in released.processes}
        self.assertIn((live.pid, live.created_at), recorded)
        self.assertIn((4242, "1"), recorded)


class Expiry(LeaseCase):
    """An expired lease keeps its scope until it is reclaimed (STO-2)."""

    def test_an_expired_lease_still_holds_its_scope(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 0, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "suite", "sprint-1", "run-2", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", "sprint-1", "run-2", (), 300, None)
        self.assertEqual(len(self.held("sprint-1")), 1,
                         "an expired lease is still held until reclaimed")
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")
        fresh = self.store.acquire("suite", "sprint-1", "run-2", (), 300, None)
        self.assertNotEqual(fresh.lease_id, lease.lease_id)


class Slot(LeaseCase):
    """GOV-6's slot rows: one per session, linked, and freeable when gone."""

    def test_one_slot_per_session_and_only_its_holder_releases(self):
        slot = self.store.acquire_slot("s1/a", "sid-1", None, 300)
        self.assertEqual(slot.state, "held")
        self.assertIsNotNone(slot.ends_at)
        self.refuse(ifc.LEASE_HELD, self.store.acquire_slot,
                    "s1/b", "sid-1", None, 300)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release_slot, slot.slot_id,
                    "sid-2")
        self.assertEqual([one.slot_id for one in self.store.held_slots("s1/a")],
                         [slot.slot_id])
        self.assertEqual(self.store.held_slots("s1/b"), [])
        released = self.store.release_slot(slot.slot_id, "sid-1")
        self.assertEqual(released.state, "released")
        self.assertEqual(self.store.held_slots(), [])
        self.refuse(ifc.ARGUMENT_MISSING, self.store.acquire_slot,
                    "", "sid-2", None, 300)
        self.refuse(ifc.ARGUMENT_MISSING, self.store.release_slot, "", "sid-2")

    def test_a_slot_records_the_session_lease_it_belongs_to(self):
        """Should-fix 10: the link is written and exposed."""
        child, live = self.spawn()
        session = self.store.acquire("session", "sid-9", "run-1", (live,), 300,
                                     None)
        slot = self.store.acquire_slot("s1/a", "sid-9", None, 1)
        self.assertEqual(self.store.slot_link(slot.slot_id), session.lease_id)
        unnamed = self.store.acquire_slot("s1/a", "sid-8", None, 60)
        self.assertIsNone(self.store.slot_link(unnamed.slot_id))
        named = self.store.acquire_slot("s1/b", "sid-7", None, 60,
                                        lease_id=session.lease_id)
        self.assertEqual(self.store.slot_link(named.slot_id), session.lease_id)

    def test_an_ended_slot_whose_session_is_dead_is_freed(self):
        """Should-fix 10: a dead session's ended slot can be freed."""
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
        reclaimed = store.reclaim_slot(slot.slot_id, ())
        self.assertEqual(reclaimed.state, "reclaimed")
        self.assertEqual(store.held_slots("s1/a"), [])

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


class Store(LeaseCase):
    """A store of the wrong shape refuses; it is never read as 'no leases'."""

    def test_a_store_without_the_lease_tables_refuses(self):
        trace = self.tmp / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        with self.assertRaises(state_schema.SchemaRefused) as caught:
            lease_store.LeaseStore(trace)
        self.assertEqual(caught.exception.code, "schema_incomplete")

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
            self.assertEqual(caught.exception.code, "store_unreadable",
                             f"{path.name} was not refused as unreadable")
        with self.assertRaises(state_schema.SchemaRefused) as caught:
            lease_store.LeaseStore(self.tmp / "absent.db")
        self.assertEqual(caught.exception.code, "store_missing")

    def test_two_stores_on_one_file_see_one_lease(self):
        store = self.open_store()
        lease = store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        other = self.open_store(create=False)
        self.assertEqual([one.lease_id for one in other.held()], [lease.lease_id])
        self.assertEqual(other.release(lease.lease_id, "run-1").state, "released")
        self.assertEqual(store.held("sprint-1"), [])


class Busy(LeaseCase):
    """B5: a busy store refuses a retryable code, and a close holds no lock."""

    def test_a_busy_store_refuses_lock_held(self):
        other = state_schema.open_control(self.db)
        self.addCleanup(other.close)
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        other.execute("BEGIN IMMEDIATE")
        self.addCleanup(rollback, other)
        self.refuse(ifc.LOCK_HELD, self.store.acquire,
                    "ci", "busy", "run-2", (), 60)
        self.refuse(ifc.LOCK_HELD, self.store.release, lease.lease_id, "run-1")
        self.refuse(ifc.LOCK_HELD, self.store.acquire_slot,
                    "s1/a", "sid-busy", None, 60)
        other.execute("ROLLBACK")
        self.assertEqual(self.store.release(lease.lease_id, "run-1").state,
                         "released")

    def test_a_close_does_not_hold_the_write_lock_while_it_deletes(self):
        tree = self.wt / "big"
        for outer in range(30):
            folder = tree / str(outer)
            folder.mkdir(parents=True)
            for inner in range(200):
                (folder / str(inner)).write_bytes(b"")
        lease = self.store.acquire("worktree", "big", "run-1", (), 300,
                                   str(tree))
        writer = subprocess.Popen(
            [sys.executable, "-c", self.WRITER, str(ROOT / "core"),
             str(self.db), str(self.tmp / "stop")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop, writer)
        self.assertEqual(writer.stdout.readline().strip(), "ready")
        closed = self.store.close_worktree(lease.lease_id, "run-1")
        self.assertEqual(closed.state, "released")
        (self.tmp / "stop").write_text("stop", encoding="utf-8")
        report = writer.stdout.read().strip()
        writer.wait(timeout=120)
        writer.stdout.close()
        self.assertRegex(report, r"worst=\d+\.\d+")
        worst = float(report.split("worst=")[1].split()[0])
        self.assertLess(worst, 1.5,
                        f"a writer waited {worst}s behind a close: {report}")
        self.assertNotIn("locked", report, report)
        self.assertNotIn("busy", report, report)
        self.assertIn("errors= ", report.replace("errors=", "errors= "), report)

    WRITER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import lease_store
store = lease_store.LeaseStore(sys.argv[2])
import os
print("ready", flush=True)
worst = 0.0
errors = []
n = 0
while not os.path.exists(sys.argv[3]):
    start = time.time()
    try:
        store.acquire_slot("s1/w", "sid-%d" % n, None, 6)
        n += 1
    except ifc.InterfaceRefused as exc:
        errors.append(exc.code)
    except Exception as exc:                       # noqa: BLE001 - reported
        errors.append(type(exc).__name__ + ":" + str(exc))
    worst = max(worst, time.time() - start)
    time.sleep(0.02)
print("worst=%.1f slots=%d errors=%s" % (worst, n, ",".join(errors)), flush=True)
store.close()
"""

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:  # pragma: no cover
            pass


class Guard(LeaseCase):
    """The one-holder rule holds on every verb, not only on INSERT."""

    def test_a_replace_cannot_take_a_held_scope(self):
        held = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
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
            self.assertIn("lease_held", str(caught.exception),
                          f"{statement.split()[0:3]} did not hit the guard")
        self.assertEqual(self.held("sprint-1"), [held.lease_id])
        self.assertEqual(
            conn.execute("SELECT owner_id FROM leases WHERE id=?",
                         (held.lease_id,)).fetchone()["owner_id"], "run-1")

    def test_an_update_cannot_hide_a_holder(self):
        held = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE leases SET scope='sprint-2' WHERE id=?",
                     (held.lease_id,))
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "suite", "sprint-2", "run-2", (), 300, None)
        self.assertEqual(self.store.acquire("suite", "sprint-1", "run-2", (),
                                            300, None).state, "held")

    def test_a_released_lease_is_final(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        self.store.release(lease.lease_id, "run-1")
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            conn.execute("UPDATE leases SET owner_id='run-2' WHERE id=?",
                         (lease.lease_id,))
        self.assertIn("lease_final", str(caught.exception))


class PathRule(LeaseCase):
    """B1: one folder has one key, whatever spelling a caller uses."""

    def spellings(self, tree):
        variants = ["\\\\?\\" + str(tree), str(tree).upper(),
                    str(tree).replace("\\", "/") + "/", str(tree) + "."]
        short = short_path(tree)
        if short and os.path.normcase(short) != os.path.normcase(str(tree)):
            variants.append(short)
        return variants

    def test_another_spelling_of_one_folder_is_one_holder(self):
        tree = self.tree("shared")
        lease = self.store.acquire("worktree", "s1", "A", (), 300, str(tree))
        for spelling in self.spellings(tree):
            with self.subTest(spelling=spelling):
                self.refuse(ifc.LEASE_HELD, self.store.acquire,
                            "worktree", "s2", "B", (), 300, spelling)
        self.assertEqual(self.held("s1"), [lease.lease_id])

    def test_a_parent_and_a_child_folder_overlap(self):
        parent = self.wt / "p"
        child = parent / "child"
        grandchild = child / "deeper"
        grandchild.mkdir(parents=True)
        self.store.acquire("worktree", "p", "A", (), 300, str(parent))
        # a child, and a tree three levels down, are the same folder once
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "worktree", "p/child", "B", (), 300, str(child))
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "worktree", "p/deeper", "B", (), 300, str(grandchild))
        self.assertEqual(self.store.close_worktree(self.held("p")[0],
                                                   "A").state, "released")
        self.assertFalse(parent.exists())

    def test_a_close_refuses_a_folder_another_lease_holds(self):
        """B1: a row that overlaps another lease's folder is not deleted."""
        first = self.tree("mx", files=("a.txt",))
        second = self.tree("mx2", files=("b.txt",))
        one = self.store.acquire("worktree", "one", "A", (), 300, str(first))
        two = self.store.acquire("worktree", "two", "B", (), 300, str(second))
        # a store written before the rule (or edited) could hold the same
        # folder twice; the close must still not take the other lease's tree
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE leases SET tmp_dir=? WHERE id=?",
                     (str(second), one.lease_id))
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree, one.lease_id,
                    "A")
        self.assertTrue((second / "b.txt").is_file())
        # either direction is refused while the other holds the folder; put the
        # row back where it was and the untouched lease closes
        conn.execute("UPDATE leases SET tmp_dir=? WHERE id=?",
                     (str(first), one.lease_id))
        self.assertEqual(self.store.close_worktree(two.lease_id, "B").state,
                         "released")
        self.assertTrue((first / "a.txt").is_file())

    def test_a_close_refuses_the_root_itself(self):
        """B1: a row that names the class root is not a tree to delete."""
        other = self.tree("bystander", files=("a.txt",))
        lease = self.store.acquire("worktree", "root", "A", (), 300, str(other))
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE leases SET tmp_dir=? WHERE id=?",
                     (str(self.wt), lease.lease_id))
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree, lease.lease_id,
                    "A")
        self.assertTrue(self.wt.is_dir())
        self.assertTrue((other / "a.txt").is_file())

    def test_a_close_removes_the_spelling_it_checked(self):
        tree = self.tree("spell", files=("a.txt",))
        short = short_path(tree)
        spelling = short if short and os.path.normcase(short) != \
            os.path.normcase(str(tree)) else "\\\\?\\" + str(tree)
        lease = self.store.acquire("worktree", "spell", "A", (), 300, spelling)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")
        self.assertFalse(tree.exists())


class Ruling(LeaseCase):
    """The lead's ruling on unsaved work (round 2)."""

    def setUp(self):
        super().setUp()
        if GIT is None:
            self.fail("git is required for the ruling's tests and is not on PATH")

    def repo(self, name="src"):
        """A repository with a remote-tracking branch, so `--remotes` is not empty."""
        source = self.tmp / name
        source.mkdir()
        git("init", "-q", cwd=source)
        (source / "f.txt").write_text("one", encoding="utf-8")
        git("add", ".", cwd=source)
        git("commit", "-qm", "one", cwd=source)
        git("remote", "add", "origin", str(source), cwd=source)
        git("fetch", "-q", "origin", cwd=source)
        return source

    def test_a_dirty_worktree_is_refused_and_named(self):
        source = self.repo()
        tree = self.wt / "lane-dirty"
        self.assertEqual(git("worktree", "add", "-b", "lane", str(tree),
                             cwd=source).returncode, 0)
        (tree / "f.txt").write_text("uncommitted", encoding="utf-8")
        (tree / "new.txt").write_text("untracked", encoding="utf-8")
        lease = self.store.acquire("worktree", "lane-dirty", "A", (), 300,
                                   str(tree))
        error = self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                            lease.lease_id, "A")
        self.assertIn("unsaved work", error.detail)
        self.assertIn("new.txt", error.detail)
        self.assertTrue((tree / "new.txt").is_file())
        self.assertEqual(self.held("lane-dirty"), [lease.lease_id])

    def test_a_commit_on_no_remote_branch_is_refused(self):
        source = self.repo()
        clone = self.wt / "lane-clone"
        self.assertEqual(git("clone", "-q", str(source), str(clone),
                             cwd=self.tmp).returncode, 0)
        (clone / "f.txt").write_text("unpushed", encoding="utf-8")
        self.assertEqual(git("commit", "-qam", "unpushed", cwd=clone).returncode, 0)
        lease = self.store.acquire("worktree", "lane-clone", "A", (), 300,
                                   str(clone))
        error = self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                            lease.lease_id, "A")
        self.assertIn("remote-tracking", error.detail)
        self.assertTrue((clone / ".git").exists())

    def test_a_clean_linked_worktree_closes_and_frees_its_branch(self):
        source = self.repo()
        tree = self.wt / "lane"
        self.assertEqual(git("worktree", "add", "-b", "lane", str(tree),
                             cwd=source).returncode, 0)
        lease = self.store.acquire("worktree", "lane", "A", (), 300, str(tree))
        closed = self.store.close_worktree(lease.lease_id, "A")
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists())
        listing = git("worktree", "list", cwd=source).stdout
        self.assertNotIn(str(tree).replace("\\", "/"), listing.replace("\\", "/"))
        self.assertEqual(git("branch", "-D", "lane", cwd=source).returncode, 0,
                         "the branch is still held by a stale registration")

    def test_a_clean_clone_closes(self):
        source = self.repo()
        clone = self.wt / "lane-clean"
        self.assertEqual(git("clone", "-q", str(source), str(clone),
                             cwd=self.tmp).returncode, 0)
        lease = self.store.acquire("worktree", "lane-clean", "A", (), 300,
                                   str(clone))
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")
        self.assertFalse(clone.exists())

    def test_a_git_that_cannot_answer_refuses(self):
        source = self.repo()
        clone = self.wt / "lane-unknown"
        self.assertEqual(git("clone", "-q", str(source), str(clone),
                             cwd=self.tmp).returncode, 0)
        blind = self.open_store(git_exe=str(self.tmp / "no-such-git.exe"))
        lease = blind.acquire("worktree", "lane-unknown", "A", (), 300, str(clone))
        error = self.refuse(ifc.LEASE_INVALID, blind.close_worktree,
                            lease.lease_id, "A")
        self.assertIn("cannot answer", error.detail)
        self.assertTrue((clone / "f.txt").is_file())

    def test_the_lead_may_discard_with_a_recorded_reason(self):
        source = self.repo()
        tree = self.wt / "lane-gone"
        self.assertEqual(git("worktree", "add", "-b", "gone", str(tree),
                             cwd=source).returncode, 0)
        (tree / "keep.txt").write_text("would be lost", encoding="utf-8")
        lease = self.store.acquire("worktree", "lane-gone", "A", (), 300,
                                   str(tree))
        self.refuse(ifc.ARGUMENT_MISSING, self.store.close_worktree,
                    lease.lease_id, "A", discard_unsaved=True)
        closed = self.store.close_worktree(
            lease.lease_id, "A", reason="the fixture is rebuilt", 
            discard_unsaved=True)
        self.assertEqual(closed.state, "released")
        self.assertIn("the fixture is rebuilt", closed.release_reason)
        self.assertIn("discarded unsaved work", closed.release_reason)
        self.assertFalse(tree.exists())


class Utc(LeaseCase):
    """Should-fix 9: UTC only, so a zone change never moves an expiry."""

    def test_the_store_writes_utc_with_a_zone_marker(self):
        lease = self.store.acquire("ci", "utc", "A", (), 60, None)
        self.assertTrue(lease.ends_at.endswith("Z"), lease.ends_at)
        self.assertEqual(len(lease.ends_at), len("2030-01-01T00:00:00Z"))

    def test_the_default_clock_is_utc(self):
        """Should-fix 9: the wall clock itself, not only a Z on the end."""
        lease = self.store.acquire("ci", "wall", "A", (), 3600, None)
        ends = datetime.strptime(lease.ends_at, lease_store.TIME_FORMAT)
        ends = ends.replace(tzinfo=timezone.utc)
        expected = datetime.now(timezone.utc) + timedelta(seconds=3600)
        gap = abs((ends - expected).total_seconds())
        self.assertLess(gap, 120,
                        f"the store's clock is {gap}s away from UTC: "
                        f"{lease.ends_at}")

    def test_a_clock_set_back_does_not_free_a_lease(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("ci", "back", "A", (), 3600, None)
        clock.advance(hours=-2)
        self.refuse(ifc.LEASE_NOT_EXPIRED, store.reclaim, lease.lease_id, ())
        self.refuse(ifc.LEASE_NOT_EXPIRED, store.release_overdue,
                    lease.lease_id, "lead-1", "x", ())

    def test_a_daylight_saving_fallback_does_not_move_an_expiry(self):
        # the fallback repeats an hour of local time; the store never reads
        # local time, so an hour of UTC is an hour
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("ci", "dst", "A", (), 1800, None)
        clock.advance(minutes=29)
        self.refuse(ifc.LEASE_NOT_EXPIRED, store.reclaim, lease.lease_id, ())
        clock.advance(minutes=2)
        self.assertEqual(store.reclaim(lease.lease_id, ()).state, "reclaimed")

    def test_a_time_that_is_not_the_one_format_is_refused(self):
        lease = self.store.acquire("ci", "shape", "A", (), 0, None)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE leases SET ends_at='2026-12-21T00:00:00' WHERE id=?",
                     (lease.lease_id,))
        self.refuse(ifc.LEASE_INVALID, self.store.reclaim, lease.lease_id, ())
        self.refuse(ifc.LEASE_INVALID, self.store.release_overdue,
                    lease.lease_id, "lead-1", "x", ())


class Nits(LeaseCase):
    """The round-2 nits: every odd argument is a documented refusal."""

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
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_path_object_is_a_refusal_or_a_path(self):
        tree = self.tree("path-object", files=("a.txt",))
        lease = self.store.acquire("worktree", "path-object", "A", (), 300,
                                   self.wt / "path-object")
        self.assertEqual(self.store.close_worktree(lease.lease_id, "A").state,
                         "released")
        self.assertFalse(tree.exists())
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.store.acquire("ci", self.wt / "not-a-scope", "A", (), 60, None)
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
