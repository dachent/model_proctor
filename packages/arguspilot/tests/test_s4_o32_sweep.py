#!/usr/bin/env python3
"""STO-1/STO-2 (S4-O32): the class sweep, third pass — Part Q of the fourth
repairs review.

Every node drives the shipped `Governor.tick()` over a temporary governor root
(the kit's own start-up path). The rules:

  * Q-1 — a `sessions/<sid>` folder lives while the sessions row of that sid is
    not ended or a lease of that session is held, read from the sessions table
    (not from the spelling of a lease's scope), and the folder's lifetime is the
    plan's D3 trace lifetime (14 days), in the sweeper's one table;
  * Q-2 — the sweep's own `.trash` is no entry: it is never planned, never
    counted against the class cap;
  * Q-3 — one path key (extended prefix, 8.3, case) for every comparison,
    `assert_sweepable` included, and the governor's own roots are declared;
  * Q-4 — a repository goes only when nothing in it is unsaved, by the store's
    own check, with a cleaned git environment; a clean linked worktree and a
    clean bare repository do go, and a dead lane beside a leased one goes too;
  * Q-5 — what is kept is not counted as removed: the class is evicted to its
    cap or named;
  * Q-6 — an unaccepted restore sweeps nothing, and a scope with `..` is
    refused;
  * Q-7 — the repository bound is "more than 64", not "64".
"""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import sweeper  # noqa: E402

OLD_S = 30 * 86400
GIT = gov_kit.real_git()
GIT_ENV = dict(os.environ)
GIT_ENV.update({"GIT_AUTHOR_NAME": "a fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "a fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})


def old(path, stamp=None):
    moment = time.time() - OLD_S if stamp is None else stamp
    os.utime(path, (moment, moment))
    return path


def aged(path, seconds, stamp=None):
    moment = time.time() - seconds if stamp is None else stamp
    os.utime(path, (moment, moment))
    return path


def folder(base, name, touched=True):
    path = Path(base) / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "a-file").write_text("content\n", encoding="utf-8")
    return old(path) if touched else path


def file_entry(base, name, size=10240):
    path = Path(base) / name
    path.write_text("x" * size, encoding="utf-8")
    return old(path)


def git(path, *argv, check=True, env=None):
    done = subprocess.run([GIT, "-C", str(path), *argv], capture_output=True,
                          text=True, timeout=300, env=env or GIT_ENV)
    if check and done.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(argv), done.stderr[-400:]))
    return done


def make_remote(base, name="remote.git"):
    remote = Path(base) / name
    done = subprocess.run([GIT, "init", "--bare", "--quiet", str(remote)],
                          capture_output=True, text=True, timeout=300,
                          env=GIT_ENV)
    if done.returncode != 0:
        raise AssertionError("git init --bare: %s" % done.stderr[-400:])
    return remote


def make_repo(path, remote=None, commit=True):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    if commit:
        (path / "a-file").write_text("content\n", encoding="utf-8")
        git(path, "add", "a-file")
        git(path, "commit", "-qm", "the base")
    if remote is not None:
        git(path, "remote", "add", "origin", str(remote))
        git(path, "push", "-q", "origin", "HEAD")
    return path


def seed(base, name="seed"):
    """One repository with one pushed commit on main, and its bare remote."""
    remote = make_remote(base, "remote-" + name + ".git")
    repo = Path(base) / name
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    (repo / "a.txt").write_text("content\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "the base")
    git(repo, "branch", "-M", "main")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "origin", "main")
    git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    return repo, remote


def worktree(main, path, branch):
    """A linked worktree, the shape `lane_workspace.prepare` makes."""
    git(main, "worktree", "add", "-q", "-b", branch, str(path))
    return Path(path)


def kept_details(report, path):
    return [row.get("detail") or "" for row in report.get("kept") or ()
            if row.get("path") == str(path)]


def moved_paths(report):
    return {row.get("path") for row in report.get("moved") or ()}


class SweepCase(GovCase):
    """The class roots under the governor's own area, and one tick."""

    def setUp(self):
        super().setUp()
        self.base = self.roots.tmp
        for name in ("cache", "sessions", "sandbox"):
            place = self.base / name
            place.mkdir(parents=True, exist_ok=True)
            os.environ["BVH_PATH_" + name.upper()] = str(place)

    def world(self, **over):
        over.setdefault("targets", [])
        return self.governor(**over)

    def classes_of(self, governor):
        return self.tick(governor).sweep["classes"]

    def cap(self, name, value):
        saved = sweeper.CLASS_CAPS.get(name)
        sweeper.CLASS_CAPS[name] = value
        self.addCleanup(sweeper.CLASS_CAPS.__setitem__, name, saved)

    def sessions_root(self):
        return Path(os.environ["BVH_PATH_SESSIONS"])

    def session_row(self, sid, state, lease_id=None):
        self.conn.execute(
            "INSERT INTO sessions (sid, name, state, lease_id) VALUES (?,?,?,?)",
            (sid, sid, state, lease_id))
        self.conn.commit()


class Q1Sessions(SweepCase):
    """Q-1: the sessions table decides, and the trace keeps its 14 days."""

    def test_a_live_sessions_folder_is_kept(self):
        governor = self.world(targets=[dict(gov_kit.TARGET)])
        self.tick(governor)                     # a start: a real session row
        row = self.conn.execute(
            "SELECT sid, state FROM sessions ORDER BY rowid LIMIT 1").fetchone()
        self.assertIsNotNone(row, "the start wrote no session row")
        sid = row["sid"]
        self.assertEqual(row["state"], "active", dict(row))
        place = self.sessions_root() / sid
        place.mkdir(parents=True, exist_ok=True)
        (place / "trace.db").write_bytes(b"trace\n" * 100)
        aged(place, 8 * 86400)
        report = self.classes_of(governor)
        self.assertTrue(place.is_dir(), report)
        self.assertNotIn(str(place), moved_paths(report), report)

    def test_a_dead_sessions_trace_is_kept_fourteen_days(self):
        governor = self.world()
        sessions = self.sessions_root()
        young = sessions / "sess-8d-old"
        young.mkdir()
        (young / "trace.db").write_bytes(b"trace\n" * 100)
        aged(young, 8 * 86400)
        dead = sessions / "sess-15d-old"
        dead.mkdir()
        (dead / "trace.db").write_bytes(b"trace\n" * 100)
        aged(dead, 15 * 86400)
        report = self.classes_of(governor)
        self.assertTrue(young.is_dir(), report)
        self.assertFalse(dead.is_dir(), report)
        self.assertIn(str(dead), moved_paths(report), report)

    def test_a_closed_session_with_its_lease_held_is_kept(self):
        governor = self.world()
        lease = governor.leases().acquire(
            "session", "s7a/lane-a/0badc0de", "governor", ttl_seconds=3600)
        self.session_row("sess-closed-held", "closed", lease.lease_id)
        self.session_row("sess-closed-free", "closed")
        sessions = self.sessions_root()
        held = sessions / "sess-closed-held"
        held.mkdir()
        (held / "trace.db").write_bytes(b"trace\n" * 100)
        old(held)
        free = sessions / "sess-closed-free"
        free.mkdir()
        (free / "trace.db").write_bytes(b"trace\n" * 100)
        old(free)
        report = self.classes_of(governor)
        self.assertTrue(held.is_dir(), report)
        self.assertFalse(free.is_dir(), report)
        self.assertIn(str(free), moved_paths(report), report)


class Q3Key(SweepCase):
    """Q-3: one path key for every comparison, the guard included."""

    def keep_env(self, **values):
        saved = {name: os.environ.get(name) for name in values}
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

        def restore():
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore)

    def test_a_class_root_at_custody_by_an_extended_path_is_refused(self):
        custody = self.roots.custody
        stale = folder(custody, "ev-ext-custody")
        self.keep_env(BVH_PATH_CUSTODY=str(custody),
                      BVH_PATH_CACHE="\\\\?\\" + str(custody))
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertTrue(any("is_another_root" in str(row.get("code"))
                            for row in report["named"]), report)

    def test_a_class_root_at_the_governors_custody_is_refused(self):
        custody = self.roots.custody
        stale = folder(custody, "ev-unset-env")
        self.keep_env(BVH_PATH_CUSTODY=None, BVH_PATH_CACHE=str(custody))
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertTrue(any("is_another_root" in str(row.get("code"))
                            or "contains_declared_root" in str(row.get("code"))
                            for row in report["named"]), report)

    def test_a_short_spelling_of_the_custody_is_the_custody(self):
        import ctypes
        custody = self.roots.custody
        buffer = ctypes.create_unicode_buffer(600)
        written = ctypes.windll.kernel32.GetShortPathNameW(
            str(custody), buffer, len(buffer))
        if not written or os.path.normcase(buffer.value) == os.path.normcase(
                str(custody)):
            self.skipTest("this volume hands no 8.3 spelling for the folder")
        stale = folder(custody, "ev-short-custody")
        self.keep_env(BVH_PATH_CUSTODY=str(custody),
                      BVH_PATH_CACHE=buffer.value)
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertTrue(any("is_another_root" in str(row.get("code"))
                            for row in report["named"]), report)


class Q4Repos(SweepCase):
    """Q-4: the store's own check, a cleaned git environment, and the shapes."""

    def held(self, report, path):
        return " ".join(kept_details(report, path))

    def test_a_skip_worktree_edit_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = make_repo(wt / "skip-wt", remote=make_remote(self.base, "r-skip"))
        git(repo, "update-index", "--skip-worktree", "a-file")
        (repo / "a-file").write_text("changed\n", encoding="utf-8")
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("uncommitted work", self.held(report, repo), report)

    def test_an_assume_unchanged_edit_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = make_repo(wt / "assume-wt",
                         remote=make_remote(self.base, "r-assume"))
        git(repo, "update-index", "--assume-unchanged", "a-file")
        (repo / "a-file").write_text("changed\n", encoding="utf-8")
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("uncommitted work", self.held(report, repo), report)

    def test_a_stash_below_the_top_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        remote = make_remote(self.base, "r-stash2")
        repo = make_repo(wt / "stash-below-top", remote=remote)
        (repo / "a-file").write_text("first\n", encoding="utf-8")
        git(repo, "stash", "push", "-q", "-m", "first")
        (repo / "a-file").write_text("second\n", encoding="utf-8")
        git(repo, "stash", "push", "-q", "-m", "second")
        git(repo, "push", "-q", "origin", "refs/stash:refs/heads/stashes")
        git(repo, "fetch", "-q")
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("unpushed", self.held(report, repo), report)

    def test_an_ambient_git_dir_does_not_blind_the_sweep(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        clean = make_repo(self.base / "ambient-clean",
                          remote=make_remote(self.base, "r-ambient"))
        dirty = make_repo(wt / "dirty-ambient")
        (dirty / "precious.txt").write_text("kept\n", encoding="utf-8")
        old(dirty)
        saved = {name: os.environ.get(name)
                 for name in ("GIT_DIR", "GIT_WORK_TREE")}
        os.environ["GIT_DIR"] = str(clean / ".git")
        os.environ["GIT_WORK_TREE"] = str(clean)
        try:
            report = self.classes_of(governor)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.assertTrue(dirty.is_dir(), report)
        self.assertIn("uncommitted work", self.held(report, dirty), report)

    def test_a_clean_linked_worktree_goes_and_is_deregistered(self):
        main, _remote = seed(self.base, "main-lw")
        wt = Path(os.environ["BVH_PATH_WT"])
        clean = worktree(main, wt / "lane-1-clean", "lane-clean")
        git(main, "push", "-q", "origin", "lane-clean")
        unpushed = worktree(main, wt / "lane-2-unpushed", "lane-unpushed")
        (unpushed / "b.txt").write_text("b\n", encoding="utf-8")
        git(unpushed, "add", "b.txt")
        git(unpushed, "commit", "-qm", "unpushed")
        old(clean)
        old(unpushed)
        governor = self.world()
        report = self.classes_of(governor)
        self.assertFalse(clean.exists(), report)
        self.assertIn(str(clean), moved_paths(report), report)
        self.assertTrue(unpushed.is_dir(), report)
        self.assertIn("unpushed", self.held(report, unpushed), report)
        listing = git(main, "worktree", "list", "--porcelain").stdout
        self.assertNotIn(str(clean), listing,
                         "the moved worktree is still registered")

    def test_a_dead_lane_beside_a_leased_lane_goes(self):
        main, _remote = seed(self.base, "main-lanes")
        wt = Path(os.environ["BVH_PATH_WT"])
        container = wt / "example-assignment"
        container.mkdir(parents=True, exist_ok=True)
        live = worktree(main, container / "s7a-lane-a", "lane-a")
        git(main, "push", "-q", "origin", "lane-a")
        dead = worktree(main, container / "s7a-lane-dead", "lane-dead")
        git(main, "push", "-q", "origin", "lane-dead")
        old(container)
        old(dead)
        governor = self.world()
        governor.leases().acquire(
            "worktree", "s7a/lane-a", "governor",
            (ifc.ProcessIdentity.current(),), 3600, tmp_dir=str(live))
        report = self.classes_of(governor)
        self.assertTrue(live.is_dir(), report)
        self.assertFalse(dead.exists(), report)
        self.assertIn(str(dead), moved_paths(report), report)

    def test_a_clean_bare_repository_goes(self):
        _seed, remote = seed(self.base, "bare-src")
        wt = Path(os.environ["BVH_PATH_WT"])
        bare = wt / "bare-clean.git"
        done = subprocess.run([GIT, "clone", "--bare", "--quiet",
                               str(remote), str(bare)],
                              capture_output=True, text=True, timeout=300,
                              env=GIT_ENV)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        git(bare, "config", "remote.origin.fetch",
            "+refs/heads/*:refs/remotes/origin/*")
        git(bare, "fetch", "-q", "origin")
        old(bare)
        governor = self.world()
        report = self.classes_of(governor)
        self.assertFalse(bare.exists(), report)
        self.assertIn(str(bare), moved_paths(report), report)

    def test_a_bare_repository_with_an_unpushed_ref_is_held(self):
        main, remote = seed(self.base, "bare-src2")
        wt = Path(os.environ["BVH_PATH_WT"])
        bare = wt / "bare-dirty.git"
        done = subprocess.run([GIT, "clone", "--bare", "--quiet",
                               str(remote), str(bare)],
                              capture_output=True, text=True, timeout=300,
                              env=GIT_ENV)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        (main / "b.txt").write_text("b\n", encoding="utf-8")
        git(main, "add", "b.txt")
        git(main, "commit", "-qm", "local only")
        git(bare, "fetch", "-q", str(main),
            "refs/heads/main:refs/heads/local-only")
        old(bare)
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(bare.is_dir(), report)
        self.assertIn("unpushed", self.held(report, bare), report)


class Q5Cap(SweepCase):
    """Q-5: what is kept is not counted as removed; the class is evicted or named."""

    def test_an_expired_lease_is_not_counted_as_removed(self):
        governor = self.world()
        cache = Path(os.environ["BVH_PATH_CACHE"])
        leased = file_entry(cache, "expired-still-held", 10240)
        unleased = file_entry(cache, "unleased-victim", 10240)
        stamp = time.time()
        os.utime(leased, (stamp - 2000, stamp - 2000))
        os.utime(unleased, (stamp - 1000, stamp - 1000))
        lease = governor.leases().acquire("suite", "suite-expired", "agent",
                                          ttl_seconds=1, tmp_dir=str(leased))
        time.sleep(2.2)
        self.assertLess(lease.ends_at, governor.now(), "the lease did not expire")
        self.cap("cache", 12000)
        report = self.classes_of(governor)
        self.assertTrue(leased.exists(), report)
        self.assertFalse(unleased.exists(), report)
        self.assertIn(str(unleased), moved_paths(report), report)

    def test_a_kept_dirty_worktree_does_not_stop_the_eviction(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        dirty = make_repo(wt / "dirty-old")
        (dirty / "precious.txt").write_text("kept\n", encoding="utf-8")
        clean = make_repo(wt / "clean-new",
                          remote=make_remote(self.base, "r-cap2"))
        stamp = time.time()
        os.utime(dirty, (stamp - 2000, stamp - 2000))
        os.utime(clean, (stamp - 1000, stamp - 1000))
        total, _failures = sweeper.usage_bytes(wt)
        self.cap("wt", total - 1)
        report = self.classes_of(governor)
        self.assertTrue(dirty.is_dir(), report)
        self.assertFalse(clean.exists(), report)
        self.assertIn(str(clean), moved_paths(report), report)

    def test_a_class_with_nothing_evictable_is_named_over_cap(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        dirty = make_repo(wt / "only-dirty")
        (dirty / "precious.txt").write_text("kept\n", encoding="utf-8")
        total, _failures = sweeper.usage_bytes(wt)
        self.cap("wt", total // 2)
        report = self.classes_of(governor)
        self.assertTrue(dirty.is_dir(), report)
        self.assertTrue(any(row.get("code") == "over_cap"
                            for row in report["named"]), report)


class Q6Restore(SweepCase):
    """Q-6: no sweep during an unaccepted restore, and no `..` scope."""

    def test_an_unaccepted_restore_sweeps_nothing(self):
        import backup
        import ledger as ledger_module
        store = ledger_module.Ledger(conn=self.conn)
        record = backup.take(store, self.base / "backup.db",
                             at="2026-12-30T00:00:00")
        self.conn.close()
        backup.restore(record.path, self.roots.db, at="2026-12-30T00:00:01",
                       replace=True)
        governor = self.world()
        cache = Path(os.environ["BVH_PATH_CACHE"])
        stale = folder(cache, "stale-unaccepted")
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertEqual(report["state"], "held", report)
        self.assertTrue(any(row.get("code") == "restore_unaccepted"
                            for row in report["named"]), report)

    def test_a_session_scope_with_dotdot_is_refused(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        victim = folder(wt, "escape")
        governor.leases().acquire("session", "..\\wt\\escape", "governor",
                                  ttl_seconds=3600)
        report = self.classes_of(governor)
        self.assertFalse(victim.exists(), report)
        self.assertIn(str(victim), moved_paths(report), report)
        self.assertTrue(any(row.get("class") == "leases"
                            and row.get("code") == ifc.LEASE_INVALID
                            for row in report["named"]), report)


class Q7Bound(SweepCase):
    """Q-7: the bound is "more than the limit", not "the limit"."""

    def test_the_repository_bound_is_more_than_the_limit(self):
        import sweep_classes
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        saved = sweep_classes.GIT_LIMIT
        sweep_classes.GIT_LIMIT = 3
        self.addCleanup(setattr, sweep_classes, "GIT_LIMIT", saved)
        at_limit = folder(wt, "three-repos")
        for index in range(3):
            make_repo(at_limit / ("r%d" % index),
                      remote=make_remote(self.base, "r-at-%d" % index))
        over = folder(wt, "four-repos")
        for index in range(4):
            make_repo(over / ("r%d" % index))
        old(at_limit)
        old(over)
        report = self.classes_of(governor)
        self.assertFalse(at_limit.exists(), report)
        self.assertIn(str(at_limit), moved_paths(report), report)
        self.assertTrue(over.is_dir(), report)
        self.assertIn("more than 3",
                      " ".join(kept_details(report, over)), report)


class Q2Trash(SweepCase):
    """Q-2: `.trash` is no entry — not planned, not counted against the cap."""

    def test_the_trash_folder_is_never_an_entry(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        trash = wt / ".trash"
        inner = trash / "wt-old-entry-2026-01-01T00-00-00Z"
        inner.mkdir(parents=True)
        (inner / "a-file").write_text("kept\n", encoding="utf-8")
        aged(inner, 5 * 86400)
        aged(trash, 8 * 86400)
        report = self.classes_of(governor)
        self.assertTrue(trash.is_dir(), report)
        self.assertTrue((inner / "a-file").is_file(), report)
        self.assertEqual(report["state"], "swept", report)

    def test_the_trash_folder_is_not_counted_against_the_cap(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        trash = wt / ".trash"
        trash.mkdir()
        (trash / "junk.bin").write_text("x" * 15360, encoding="utf-8")
        aged(trash, 1000)
        fresh = folder(wt, "fresh-worktree", touched=False)
        self.cap("wt", 10240)
        report = self.classes_of(governor)
        self.assertTrue(fresh.is_dir(), report)
        self.assertTrue(trash.is_dir(), report)
        self.assertEqual(report["state"], "swept", report)


if __name__ == "__main__":
    unittest.main()
