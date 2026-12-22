#!/usr/bin/env python3
"""core/lease_store.py: run leases, slot leases and the one remote-write holder.

STO-2 (plan rows 55, 61 and the 5.1 STO-2 row) and the slot rows GOV-6 counts
(4.3 S2). Every store is a `control.db` this test creates under a temporary
directory, opened through `state_schema.open_control`; nothing here touches a
real governor root, this machine's running loop or the network. The process
identities are real Windows processes this test spawns (4.3a item 6), so
liveness, a reused pid and a dead tree are observed, not mocked; on a platform
without Windows creation times those tests fail with the reason rather than
passing.

Run: python -m unittest core/tests/test_lease_store.py -v
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import state_schema  # noqa: E402
import sweeper  # noqa: E402

SLEEPER = "import time; time.sleep(120)"
ENV_KEYS = ("BVH_PATH_WT", "BVH_PATH_CACHE")


def force_remove(path):
    """Remove a temporary tree; a locked file is not a test failure."""
    try:
        shutil.rmtree(str(path), ignore_errors=False)
    except OSError:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "rd", "/s", "/q",
                            sweeper.extended_path(path)],
                           capture_output=True)
        else:
            shutil.rmtree(str(path), ignore_errors=True)


class Clock:
    """The injected clock: a fixed start, moved by the test."""

    def __init__(self, start=(2026, 12, 21, 0, 0, 0)):
        self.now = datetime(*start)

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%S")

    def advance(self, minutes):
        self.now += timedelta(minutes=minutes)


class LeaseCase(unittest.TestCase):
    """One store per test, in its own temp dir, with the wt class pointed at it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lease-store-"))
        self.addCleanup(force_remove, self.tmp)
        self.db = self.tmp / "control.db"
        self.wt = self.tmp / "wt"
        self.wt.mkdir()
        self.cache = self.tmp / "cache"
        self.cache.mkdir()
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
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


class RemoteWrite(LeaseCase):
    """sto-2-second-remote-write-lease-refused (4.3 S2; 5 #61; 5.1 SoT I4)."""

    def test_a_second_holder_is_refused(self):
        first = self.store.acquire_remote_write("example/repo", "run-1",
                                                (ifc.ProcessIdentity(4242, "7"),),
                                                300)
        self.assertEqual(first.kind, "remote_write")
        self.assertEqual(first.state, "held")
        # the key is case-insensitive: the same repo in other case is the hold
        self.refuse(ifc.LEASE_HELD, self.store.acquire_remote_write,
                    "Example/Repo", "run-2", (), 300)
        self.refuse(ifc.LEASE_HELD, self.store.acquire_remote_write,
                    "EXAMPLE/REPO", "run-3", (), 300)
        self.assertEqual([one.lease_id for one in self.store.held("example/repo")],
                         [first.lease_id])
        # a released holder frees the key for the next writer
        released = self.store.release(first.lease_id, "run-1")
        self.assertEqual(released.state, "released")
        third = self.store.acquire_remote_write("Example/Repo", "run-2", (), 300)
        self.assertNotEqual(third.lease_id, first.lease_id)

    def test_the_key_is_required(self):
        self.refuse(ifc.LEASE_INVALID, self.store.acquire_remote_write,
                    "", "run-1", (), 60)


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
        # and the one holder is the one the store can see
        self.assertEqual(len(self.store.held("sprint-1")), 1)
        self.assertEqual(self.store.held("sprint-1")[0].lease_id,
                         held[0].split(":", 1)[1])

    def test_a_full_run_and_a_targeted_run_exclude_each_other(self):
        # the suite/ab group: one run scope holds both kinds (the schema's key)
        self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", "SPRINT-1", "run-2", (), 300, None)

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
        # the recorded child is alive: an empty observation still holds
        error = self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
                            lease.lease_id, ())
        self.assertIn(str(live.pid), error.detail or str(live.pid))
        # a supplied living process holds too
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id,
                    (live,))
        # an identity without its creation time cannot be told from another
        other = self.store.acquire("worktree", "lane-unreadable", "run-1", (), 0,
                                   None)
        self.refuse(ifc.LEASE_CHILD_UNREADABLE, self.store.reclaim,
                    other.lease_id, (ifc.ProcessIdentity(child.pid, None),))
        # a dead tree is reclaimed: the child is killed and reaped first
        child.kill()
        child.wait(timeout=120)
        reclaimed = self.store.reclaim(lease.lease_id, ())
        self.assertEqual(reclaimed.state, "reclaimed")
        self.assertEqual([one.lease_id for one in self.store.held("lane-live")],
                         [])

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
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim, lease.lease_id,
                    ())
        # the same number with another creation time is another process
        reused = ifc.ProcessIdentity(child.pid, str(int(live.created_at) + 1))
        self.assertFalse(reused.same_process(live))
        stale = self.store.acquire("worktree", "lane-reused", "run-1", (reused,),
                                   0, None)
        reclaimed = self.store.reclaim(stale.lease_id, ())
        self.assertEqual(reclaimed.state, "reclaimed")
        # a supplied identity with the right number and the wrong time holds
        # nothing either, even though the number is running
        supplied = self.store.acquire("worktree", "lane-supplied", "run-1", (), 0,
                                      None)
        self.assertEqual(self.store.reclaim(supplied.lease_id, (reused,)).state,
                         "reclaimed")


class Page(LeaseCase):
    """sto-2-lease-past-end-pages (5.1 STO-2 row R24; the S7a leg delivers it)."""

    def test_a_lease_past_its_end_pages_after_fifteen_minutes(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("worktree", "lane-old", "run-1", (), 300, None)
        clock.advance(9)      # 5 min lease, 4 min past its end
        self.assertEqual(store.overdue(), [],
                         "a lease inside the grace must not page")
        clock.advance(6)      # 10 min past its end
        self.assertEqual(store.overdue(), [])
        clock.advance(5)      # exactly 15 min past its end: not yet after it
        self.assertEqual(store.overdue(), [])
        clock.advance(4)      # 19 min past its end
        rows = store.overdue()
        self.assertEqual(len(rows), 1, f"one overdue lease pages once: {rows}")
        page = rows[0]
        self.assertEqual(page["lease_id"], lease.lease_id)
        self.assertEqual(page["kind"], "worktree")
        self.assertEqual(page["scope"], "lane-old")
        self.assertEqual(page["page"], "lease_overdue")
        self.assertGreaterEqual(page["overdue_seconds"], 19 * 60)
        # a lease that has been released does not page
        store.release(lease.lease_id, "run-1")
        self.assertEqual(store.overdue(), [])

    def test_a_released_lease_never_pages(self):
        clock = Clock()
        store = self.open_store(clock=clock)
        lease = store.acquire("worktree", "lane-done", "run-1", (), 300, None)
        store.release(lease.lease_id, "run-1")
        clock.advance(120)
        self.assertEqual(store.overdue(), [])


class Close(LeaseCase):
    """sto-2-leftover-worktree-fails-close (5 #55)."""

    def worktree(self, name, files=("a.txt", "sub/b.txt")):
        tree = self.wt / name
        for relative in files:
            path = tree / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x" * 32, encoding="utf-8")
        return tree

    def test_a_leftover_worktree_fails_close(self):
        tree = self.worktree("lane-a")
        lease = self.store.acquire("worktree", "lane-a", "run-1", (), 300,
                                   str(tree))
        # a handle without delete sharing: Windows refuses the removal
        handle = open(str(tree / "a.txt"), "rb")
        try:
            error = self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                                lease.lease_id, "run-1")
            self.assertIn("leftover", (error.detail or "").lower())
        finally:
            handle.close()
        self.assertEqual([one.lease_id for one in self.store.held("lane-a")],
                         [lease.lease_id],
                         "a failed close leaves the lease held")
        self.assertTrue(tree.exists(), "a failed close removed part of a tree")
        closed = self.store.close_worktree(lease.lease_id, "run-1")
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists(), "a completed close leaves no worktree")

    def test_a_junction_is_removed_as_a_link(self):
        if os.name != "nt":
            self.fail("junctions are NTFS; the delete path of 3.4 is Windows-only")
        import _winapi
        outside = self.wt / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        (outside / "big.bin").write_bytes(b"0" * 1000000)
        tree = self.worktree("lane-b", files=("own.txt",))
        _winapi.CreateJunction(str(outside), str(tree / "link"))
        measured, failures = sweeper.usage_bytes(tree)
        self.assertEqual(failures, 0)
        self.assertLess(measured, 100000,
                        "the measurement followed the junction into its target")
        lease = self.store.acquire("worktree", "lane-b", "run-1", (), 300,
                                   str(tree))
        self.assertEqual(self.store.close_worktree(lease.lease_id, "run-1").state,
                         "released")
        self.assertFalse(tree.exists())
        self.assertTrue((outside / "keep.txt").is_file(),
                        "close deleted through the junction")
        self.assertTrue((outside / "big.bin").is_file())

    def test_a_lease_without_a_recorded_path_closes(self):
        lease = self.store.acquire("worktree", "lane-n", "run-1", (), 300, None)
        self.assertEqual(self.store.close_worktree(lease.lease_id, "run-1").state,
                         "released")

    def test_an_end_time_of_the_wrong_shape_refuses(self):
        lease = self.store.acquire("worktree", "lane-t", "run-1", (), 0, None)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE leases SET ends_at='21/12/2026 00:00' WHERE id=?",
                     (lease.lease_id,))
        # an unreadable end time is not "not expired" and not "expired": it
        # refuses, so a lease is never freed on a guess
        self.refuse(ifc.LEASE_INVALID, self.store.reclaim, lease.lease_id, ())
        self.refuse(ifc.LEASE_INVALID, self.store.release_overdue,
                    lease.lease_id, "lead-1", "cleanup", ())
        self.refuse(ifc.LEASE_INVALID, self.store.overdue)

    def test_a_path_outside_the_worktree_root_is_refused(self):        # layer 1: a path no declared root contains is refused by the resolver
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep.txt").write_text("keep", encoding="utf-8")
        lease = self.store.acquire("worktree", "lane-c", "run-1", (), 300,
                                   str(elsewhere))
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree,
                    lease.lease_id, "run-1")
        self.assertTrue((elsewhere / "keep.txt").is_file(),
                        "a path outside the class root was deleted")
        self.assertEqual([one.lease_id for one in self.store.held("lane-c")],
                         [lease.lease_id])
        # layer 2: a path inside another declared root is still not a worktree
        other_class = self.cache / "lane-d"
        other_class.mkdir()
        (other_class / "keep.txt").write_text("keep", encoding="utf-8")
        second = self.store.acquire("worktree", "lane-d", "run-1", (), 300,
                                    str(other_class))
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree,
                    second.lease_id, "run-1")
        self.assertTrue((other_class / "keep.txt").is_file(),
                        "close removed a tree that is not in the wt class root")


class Leftover(LeaseCase):
    """A worktree on disk is not released or reclaimed behind the sweeper."""

    def test_release_refuses_a_worktree_still_on_disk(self):
        tree = self.wt / "lane-r"
        tree.mkdir()
        (tree / "a.txt").write_text("x", encoding="utf-8")
        lease = self.store.acquire("worktree", "lane-r", "run-1", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-1")
        self.assertEqual(len(self.store.held("lane-r")), 1)
        self.store.close_worktree(lease.lease_id, "run-1")
        self.assertFalse(tree.exists())

    def test_reclaim_refuses_a_worktree_still_on_disk(self):
        tree = self.wt / "lane-q"
        tree.mkdir()
        (tree / "a.txt").write_text("x", encoding="utf-8")
        lease = self.store.acquire("worktree", "lane-q", "run-1", (), 0,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.reclaim, lease.lease_id, ())
        self.store.close_worktree(lease.lease_id, "run-1")

    def test_someone_elses_lease_is_not_released(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, lease.lease_id,
                    "run-2")
        self.refuse(ifc.LEASE_NOT_HELD, self.store.release, "no-such-lease",
                    "run-1")
        self.assertEqual(self.store.release(lease.lease_id, "run-1").state,
                         "released")


class Expiry(LeaseCase):
    """An expired lease keeps its scope until it is reclaimed (STO-2)."""

    def test_an_expired_lease_still_holds_its_scope(self):
        lease = self.store.acquire("suite", "sprint-1", "run-1", (), 0, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "suite", "sprint-1", "run-2", (), 300, None)
        self.refuse(ifc.LEASE_HELD, self.store.acquire,
                    "ab", "sprint-1", "run-2", (), 300, None)
        self.assertEqual(len(self.store.held("sprint-1")), 1,
                         "an expired lease is still held until reclaimed")
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state,
                         "reclaimed")
        fresh = self.store.acquire("suite", "sprint-1", "run-2", (), 300, None)
        self.assertNotEqual(fresh.lease_id, lease.lease_id)


class Slot(LeaseCase):
    """GOV-6's slot rows: one per session, only its holder releases it."""

    def test_one_slot_per_session_and_only_its_holder_releases(self):
        slot = self.store.acquire_slot("s1/a", "sid-1", None, 300)
        self.assertEqual(slot.state, "held")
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
        # a second store on the same file is the same store, not a second one
        other = self.open_store(create=False)
        self.assertEqual([one.lease_id for one in other.held()], [lease.lease_id])
        # and a release through it is the release the first store sees
        self.assertEqual(other.release(lease.lease_id, "run-1").state, "released")
        self.assertEqual(store.held("sprint-1"), [])


class Guard(LeaseCase):
    """The one-holder rule holds on every verb, not only on INSERT."""

    def test_a_replace_cannot_take_a_held_scope(self):
        held = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        for statement in (
            # a REPLACE through a new primary key: the conflict is the
            # one-holder index, and REPLACE would evict the held row
            "INSERT OR REPLACE INTO leases(id, kind, scope, owner_id, "
            "granted_at, ends_at, state) VALUES('X-1', 'suite', 'sprint-1', "
            "'run-2', 't', 't', 'held')",
            # a REPLACE through the same key
            "INSERT OR REPLACE INTO leases(id, kind, scope, owner_id, "
            "granted_at, ends_at, state) VALUES(?, 'suite', 'sprint-1', "
            "'run-2', 't', 't', 'held')",
            # a plain DELETE of a held row
            "DELETE FROM leases WHERE scope='sprint-1'",
        ):
            args = (held.lease_id,) if "?" in statement else ()
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                conn.execute(statement, args)
            self.assertIn("lease_held", str(caught.exception),
                          f"{statement.split()[0:3]} did not hit the guard")
        self.assertEqual([one.lease_id for one in self.store.held("sprint-1")],
                         [held.lease_id])
        self.assertEqual(
            conn.execute("SELECT owner_id FROM leases WHERE id=?",
                         (held.lease_id,)).fetchone()["owner_id"], "run-1")

    def test_an_update_cannot_hide_a_holder(self):
        held = self.store.acquire("suite", "sprint-1", "run-1", (), 300, None)
        conn = state_schema.open_control(self.db)
        self.addCleanup(conn.close)
        # the one-holder rule is the table's, so a moved row is a moved hold:
        # the store keeps no view that could disagree with it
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


class Contract(LeaseCase):
    """The frozen contract suite, `implemented` mode, on this implementation."""

    def test_the_lease_store_passes_the_contract_suite(self):
        def factory():
            path = Path(tempfile.mkdtemp(prefix="lease-contract-"))
            self.addCleanup(force_remove, path)
            store = lease_store.LeaseStore(path / "control.db", create=True)
            self.addCleanup(store.close)
            return store

        contract_suite.check_interface(self, "LeaseStore", factory(),
                                       expect="implemented", factory=factory)


if __name__ == "__main__":
    unittest.main()
