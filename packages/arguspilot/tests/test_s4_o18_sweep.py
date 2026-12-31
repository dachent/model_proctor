#!/usr/bin/env python3
"""STO-1/STO-2 (S4-O18): the class sweep keeps work people still need.

Every node drives the shipped `Governor.tick()` over a temporary governor root
(the kit's own start-up path). The seven findings of the S4-O10 review's Part D
are the rules:

  * a worktree with a repository anywhere under it goes only when every
    repository is clean (untracked included) and no commit is outside the
    remotes -- a stash and a detached HEAD included; an unreadable tree, a
    missing remote and a time limit are held and named (D-1);
  * the sidecar is written in the lease store's one time format and is read,
    as written, by the real `sweep_trash` (D-2);
  * a held lease protects by its class and scope, a session id included (D-3);
  * `sweeper.assert_sweepable` runs before every class root (D-4);
  * the lease read and the move share the store's write lock (D-5);
  * the real leases go into `sweeper.plan`, and a reparse point is checked
    again at the move (D-6);
  * one spelling of a path, the extended prefix included (D-7).
"""
import datetime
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

import lease_store  # noqa: E402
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


def folder(base, name):
    path = Path(base) / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "a-file").write_text("content\n", encoding="utf-8")
    return old(path)


def file_entry(base, name, size=10240):
    path = Path(base) / name
    path.write_text("x" * size, encoding="utf-8")
    return old(path)


def git(path, *argv, check=True):
    done = subprocess.run([GIT, "-C", str(path), *argv], capture_output=True,
                          text=True, timeout=300, env=GIT_ENV)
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


def kept_detail(report, path):
    for row in report.get("kept") or ():
        if row.get("path") == str(path):
            return row.get("detail") or ""
    return None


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


class WorktreeWork(SweepCase):
    """D-1: any repository at any depth; only finished work may go."""

    def test_a_stashed_worktree_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = make_repo(wt / "stashed", remote=make_remote(self.base, "r-stash"))
        (repo / "a-file").write_text("changed\n", encoding="utf-8")
        (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
        git(repo, "stash", "push", "-u", "-m", "kept work")
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("unpushed", kept_detail(report, repo) or "", report)

    def test_a_detached_unpushed_commit_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = make_repo(wt / "detached",
                         remote=make_remote(self.base, "r-detached"))
        git(repo, "checkout", "--detach", "--quiet")
        (repo / "new.txt").write_text("new\n", encoding="utf-8")
        git(repo, "add", "new.txt")
        git(repo, "commit", "-qm", "unpushed")
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("unpushed", kept_detail(report, repo) or "", report)

    def test_a_repository_deeper_than_the_old_bound_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        deep = make_repo(wt / "nested" / "a" / "b" / "c" / "dirty")
        (deep / "a-file").write_text("changed\n", encoding="utf-8")
        old(wt / "nested")
        report = self.classes_of(governor)
        self.assertTrue(deep.is_dir(), report)
        self.assertIn("uncommitted work",
                      kept_detail(report, wt / "nested") or "", report)

    def test_a_tree_past_its_time_limit_is_held(self):
        import sweep_classes
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = make_repo(wt / "slow", remote=make_remote(self.base, "r-slow"))
        self.assertEqual(
            git(repo, "rev-list", "HEAD", "--all", "--not", "--remotes")
            .stdout.strip(), "", "the fixture is not pushed")
        saved = sweep_classes.GIT_WALK_S
        sweep_classes.GIT_WALK_S = 0
        self.addCleanup(setattr, sweep_classes, "GIT_WALK_S", saved)
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("within 0s", kept_detail(report, repo) or "", report)

    def test_a_clean_pushed_worktree_is_moved(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = make_repo(wt / "clean", remote=make_remote(self.base, "r-clean"))
        self.assertEqual(git(repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(
            git(repo, "rev-list", "HEAD", "--all", "--not", "--remotes")
            .stdout.strip(), "", "the fixture is not pushed")
        old(repo)
        report = self.classes_of(governor)
        self.assertFalse(repo.is_dir(), report)
        self.assertIn(str(repo), moved_paths(report), report)

    def test_an_unreadable_repository_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = folder(wt, "unreadable")
        (repo / ".git").mkdir()
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("cannot be read", kept_detail(report, repo) or "", report)

    def test_a_worktree_with_no_remote_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = make_repo(wt / "no-remote")
        old(repo)
        report = self.classes_of(governor)
        self.assertTrue(repo.is_dir(), report)
        self.assertIn("unpushed", kept_detail(report, repo) or "", report)


class TimeFormat(SweepCase):
    """D-2: one time format, the store's own, read by the real sweep_trash."""

    def test_the_sidecar_is_in_the_stores_format_and_sweep_trash_deletes_it(self):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                              time.gmtime(time.time() - OLD_S))
        moment = datetime.datetime.strptime(
            stamp, lease_store.TIME_FORMAT).replace(
                tzinfo=datetime.timezone.utc).timestamp()
        governor = self.world()
        governor._clock.set(stamp)
        wt = Path(os.environ["BVH_PATH_WT"])
        stale = folder(wt, "expired-entry")
        old(stale, moment - OLD_S)
        report = self.classes_of(governor)
        trashed = Path([row["trash"] for row in report["moved"]
                        if row["path"] == str(stale)][0])
        side = trashed.parent / (trashed.name + ".json")
        body = json.loads(side.read_text(encoding="utf-8"))
        self.assertEqual(body.get("at"), stamp,
                         "the sidecar is not in the store's own format: %s"
                         % (body,))
        governor.leases().sweep_trash(14)
        self.assertFalse(os.path.lexists(trashed),
                         "the real sidecar was not deleted by sweep_trash")
        self.assertFalse(os.path.lexists(side), "the sidecar stayed behind")

    def test_a_swept_file_is_deleted_by_sweep_trash(self):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                              time.gmtime(time.time() - OLD_S))
        governor = self.world()
        governor._clock.set(stamp)
        cache = Path(os.environ["BVH_PATH_CACHE"])
        stale = file_entry(cache, "expired-file.bin")
        old(stale, time.time() - 2 * OLD_S)
        report = self.classes_of(governor)
        self.assertIn(str(stale), moved_paths(report), report)
        trashed = Path([row["trash"] for row in report["moved"]
                        if row["path"] == str(stale)][0])
        governor.leases().sweep_trash(14)
        self.assertFalse(os.path.lexists(trashed),
                         "a swept top-level file is never deleted")


class Leases(SweepCase):
    """D-3/D-5: a held lease protects by class and scope, under the lock."""

    def test_a_session_lease_keeps_its_session_folder(self):
        governor = self.world()
        sessions = Path(os.environ["BVH_PATH_SESSIONS"])
        stale = folder(sessions, "sess-live-1")
        lease = governor.leases().acquire("session", "sess-live-1", "governor",
                                          ttl_seconds=3600)
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertIn("held lease", kept_detail(report, stale) or "", report)
        self.assertIn(lease.lease_id,
                      {one.lease_id for one in governor.leases().held()})

    def test_a_lease_taken_at_the_move_keeps_the_entry(self):
        import sweep_classes
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        stale = folder(wt, "raced-entry")
        real = sweep_classes._leased
        acquired = {"lease": None}

        def take(entry, leases):
            if acquired["lease"] is None and str(entry) == str(stale):
                acquired["lease"] = governor.leases().acquire(
                    "worktree", str(entry), "agent-b", ttl_seconds=3600)
            return None

        sweep_classes._leased = take
        self.addCleanup(setattr, sweep_classes, "_leased", real)
        report = self.classes_of(governor)
        self.assertIsNotNone(acquired["lease"], "the race was never set up")
        self.assertTrue(stale.is_dir(), report)
        self.assertIn("held lease", kept_detail(report, stale) or "", report)
        self.assertFalse(any(row["path"] == str(stale)
                             for row in report["moved"]), report)


class Roots(SweepCase):
    """D-4/D-7: the root guards, and one spelling of a path."""

    def test_a_class_root_that_is_another_root_is_held(self):
        custody = self.roots.custody
        stale = folder(custody, "sess-custody-evidence")
        os.environ["BVH_PATH_CUSTODY"] = str(custody)
        os.environ["BVH_PATH_CACHE"] = str(custody)
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertEqual(report["state"], "held", report)
        self.assertTrue(any(row.get("class") == "cache"
                            and row.get("state") == "held"
                            and "is_another_root" in str(row.get("code"))
                            for row in report["named"]), report)
        self.assertFalse((custody / ".trash").exists(),
                         "the sweep wrote its trash into custody")

    def test_an_extended_path_class_root_is_swept(self):
        cache = Path(os.environ["BVH_PATH_CACHE"])
        stale = folder(cache, "expired-entry")
        os.environ["BVH_PATH_CACHE"] = "\\\\?\\" + str(cache)
        governor = self.world()
        report = self.classes_of(governor)
        self.assertFalse(os.path.lexists(stale), report)
        self.assertTrue(any(Path(row["path"]).name == "expired-entry"
                            for row in report["moved"]), report)


class OverCap(SweepCase):
    """D-6: the real leases reach the plan; the move re-checks the link."""

    def test_an_over_cap_class_evicts_the_unleased_entry(self):
        governor = self.world()
        cache = Path(os.environ["BVH_PATH_CACHE"])
        leased = file_entry(cache, "leased-big")
        unleased = file_entry(cache, "unleased-big")
        stamp = time.time()
        os.utime(leased, (stamp - 2000, stamp - 2000))
        os.utime(unleased, (stamp - 1000, stamp - 1000))
        governor.leases().acquire("suite", "over-cap", "agent",
                                  ttl_seconds=3600, tmp_dir=str(leased))
        self.cap("cache", 12000)
        report = self.classes_of(governor)
        self.assertTrue(leased.exists(), report)
        self.assertFalse(unleased.exists(), report)
        self.assertIn(str(unleased), moved_paths(report), report)

    def test_a_junction_swapped_after_the_plan_is_held_at_the_move(self):
        import sweep_classes
        governor = self.world()
        cache = Path(os.environ["BVH_PATH_CACHE"])
        outside = self.base / "outside-target"
        outside.mkdir()
        (outside / "precious.txt").write_text("kept\n", encoding="utf-8")
        swapped = folder(cache, "swapped-to-junc")
        real = sweep_classes._leased
        broken = {"why": None}

        def swap(entry, leases):
            if str(entry) == str(swapped) and os.path.isdir(str(swapped)) \
                    and not sweeper.is_reparse_point(swapped):
                shutil.rmtree(str(swapped))
                done = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(swapped), str(outside)],
                    capture_output=True, text=True, timeout=120)
                if done.returncode != 0:
                    broken["why"] = done.stderr
            return None

        sweep_classes._leased = swap
        self.addCleanup(setattr, sweep_classes, "_leased", real)
        self.addCleanup(lambda: os.path.isdir(str(swapped))
                        and os.rmdir(str(swapped)))
        report = self.classes_of(governor)
        if broken["why"] is not None:
            self.skipTest("this folder cannot make a junction: %s"
                          % broken["why"])
        self.assertTrue(os.path.lexists(swapped), report)
        self.assertTrue(sweeper.is_reparse_point(swapped), report)
        self.assertTrue((outside / "precious.txt").is_file(), report)
        self.assertIn("junction", kept_detail(report, swapped) or "", report)


if __name__ == "__main__":
    unittest.main()
