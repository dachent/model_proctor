#!/usr/bin/env python3
"""STO-1 (S4-O10): the class sweep runs at the tick, and it deletes nothing it
cannot prove is free.

`sweeper.sweep` existed and no shipped caller ran it; the tick only emptied
`.trash`. Every node here drives the **shipped `Governor.tick()`** over
temporary folders: the classes `wt/`, `cache/`, `sessions/` and `sandbox/` are
swept, an entry is **moved** into the worktree root's `.trash` (never deleted
outright), and each refusal is held and named -- a link or junction, a held
lease, a worktree with uncommitted or unpushed work, a class root outside the
governor's own area, and a lease store that cannot be read.
"""
import os
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402

OLD_S = 30 * 86400


def old(path):
    """An entry that has not been touched for a month."""
    stamp = time.time() - OLD_S
    os.utime(path, (stamp, stamp))
    return path


def folder(base, name, touched=True):
    path = Path(base) / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "a-file").write_text("content\n", encoding="utf-8")
    return old(path) if touched else path


def git(folder_path, *argv):
    done = subprocess.run(["git", "-C", str(folder_path), *argv],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done


class Area(GovCase):
    """The three class roots this test's governor owns, under its own area."""

    def name_roots(self, tmp):
        """Name cache, sessions and sandbox beside the state root the kit gives."""
        base = Path(tmp)
        for name in ("cache", "sessions", "sandbox"):
            place = base / name
            place.mkdir(parents=True, exist_ok=True)
            os.environ["BVH_PATH_" + name.upper()] = str(place)
            self.addCleanup(os.environ.pop, "BVH_PATH_" + name.upper(), None)
        return base

    def world(self):
        self.name_roots(self.roots_dir())
        return self.governor()

    def roots_dir(self):
        return self.wt.parent


class Moved(Area):
    """An expired, unleased entry goes -- into the trash, not to nothing."""

    def test_an_expired_entry_is_moved_to_the_trash_and_a_fresh_one_stays(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        cache = Path(os.environ["BVH_PATH_CACHE"])
        stale = folder(wt, "expired-wt-entry")
        fresh = folder(wt, "fresh-entry", touched=False)
        stale_cache = folder(cache, "expired-cache-entry")
        report = self.tick(governor)
        sweep = report.sweep
        self.assertEqual(sweep["state"], "swept", sweep)
        classes = sweep["classes"]
        moved = {row["path"] for row in classes["moved"]}
        self.assertIn(str(stale), moved, classes)
        self.assertIn(str(stale_cache), moved, classes)
        self.assertFalse(os.path.lexists(stale), "the expired entry is still there")
        self.assertFalse(os.path.lexists(stale_cache),
                         "the expired cache entry is still there")
        self.assertTrue(fresh.is_dir(), "a fresh entry was swept")
        trashed = [Path(row["trash"]) for row in classes["moved"]
                   if row["path"] == str(stale)][0]
        self.assertTrue(trashed.is_dir(), "the entry was deleted, not moved")
        self.assertTrue((trashed.parent / (trashed.name + ".json")).is_file(),
                        "a moved entry carries no sidecar")

    def test_the_trash_entry_goes_after_its_limit_through_sweep_trash(self):
        # one deletion path: the moved entry is deleted by the store's own
        # trash sweep once its sidecar's time is past the limit
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        stale = folder(wt, "expired-wt-entry")
        classes = self.tick(governor).sweep["classes"]
        trashed = Path([row["trash"] for row in classes["moved"]
                        if row["path"] == str(stale)][0])
        side = trashed.parent / (trashed.name + ".json")
        body = json.loads(side.read_text(encoding="utf-8"))
        self.assertEqual(body.get("swept"), "wt", body)
        body["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                   time.gmtime(time.time() - OLD_S))
        side.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
        governor.leases().sweep_trash(14)
        self.assertFalse(os.path.lexists(trashed),
                         "a moved entry is never deleted by the trash sweep")


class Refused(Area):
    """What the sweep holds, and says why."""

    def test_a_leased_entry_is_kept_and_named(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        stale = folder(wt, "leased-entry")
        governor.leases().acquire("worktree", str(stale), "agent-a",
                                  ttl_seconds=3600)
        classes = self.tick(governor).sweep["classes"]
        self.assertTrue(stale.is_dir(), "a leased entry was swept")
        self.assertIn(str(stale), {row["path"] for row in classes["kept"]},
                      classes)
        self.assertIn("held lease", str(classes["kept"]), classes)

    def test_a_worktree_with_uncommitted_work_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = folder(wt, "dirty-worktree")
        git(repo, "init", "-q")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "add", "a-file")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "the base")
        (repo / "a-file").write_text("changed\n", encoding="utf-8")
        old(repo)
        classes = self.tick(governor).sweep["classes"]
        self.assertTrue(repo.is_dir(), "a worktree with uncommitted work was swept")
        self.assertIn("uncommitted", str(classes["kept"]), classes)

    def test_a_worktree_with_an_unpushed_commit_is_held(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        repo = folder(wt, "unpushed-worktree")
        git(repo, "init", "-q")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "add", "a-file")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "the base")
        old(repo)
        classes = self.tick(governor).sweep["classes"]
        self.assertTrue(repo.is_dir(), "a worktree with unpushed work was swept")
        self.assertIn("unpushed", str(classes["kept"]), classes)

    def test_a_link_is_never_followed(self):
        import sweeper
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        target = Path(self.roots_dir()) / "elsewhere"
        target.mkdir()
        (target / "kept.txt").write_text("kept\n", encoding="utf-8")
        link = wt / "a-junction"
        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link),
                               str(target)], capture_output=True, text=True,
                              timeout=120)
        if done.returncode != 0:
            self.skipTest("this folder cannot make a junction: %s" % done.stderr)
        # the link's own time cannot be set on Windows, so this node asks the
        # sweeper for a zero lifetime: every top-level entry is a candidate.
        # The guard, not the age, is what is measured here.
        import sweeper
        saved = dict(sweeper.CLASS_TTL_S)
        sweeper.CLASS_TTL_S["wt"] = 0
        self.addCleanup(sweeper.CLASS_TTL_S.update, saved)
        classes = self.tick(governor).sweep["classes"]
        self.assertTrue(os.path.lexists(link), "a junction was removed or followed")
        self.assertTrue((target / "kept.txt").is_file(),
                        "the junction's target lost a file")
        self.assertIn("a link or junction is never followed",
                      str(classes["kept"]), classes)

    def test_a_class_root_outside_the_state_area_is_not_swept(self):
        self.name_roots(self.roots_dir())
        elsewhere = tempfile.mkdtemp(prefix="sweep-away-")
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        os.environ["BVH_PATH_CACHE"] = elsewhere
        governor = self.governor()
        stale = folder(elsewhere, "expired-cache-entry")
        classes = self.tick(governor).sweep["classes"]
        self.assertTrue(stale.is_dir(), "a root outside the area was swept")
        self.assertIn("cache", {row.get("class") for row in classes["outside"]},
                      classes)

    def test_a_lease_store_that_cannot_be_read_holds_the_sweep(self):
        import sweep_classes
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        stale = folder(wt, "expired-wt-entry")

        def refuse(_governor):
            raise ifc.InterfaceRefused("LeaseStore", "held",
                                       ifc.LEASE_NOT_HELD,
                                       "the store cannot be read")
        saved = sweep_classes._live_leases
        sweep_classes._live_leases = refuse
        self.addCleanup(setattr, sweep_classes, "_live_leases", saved)
        sweep = self.tick(governor).sweep
        self.assertEqual(sweep["classes"]["state"], "held", sweep)
        self.assertTrue(stale.is_dir(), "an unreadable store still swept")
        self.assertIn("cannot be read", str(sweep["classes"]), sweep)


class Crashed(Area):
    """A kill between two moves: the rest goes next tick, nothing twice."""

    def test_a_kill_between_two_moves_loses_nothing_and_moves_nothing_twice(self):
        import sweep_classes
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        first = folder(wt, "expired-one")
        second = folder(wt, "expired-two")
        real = sweep_classes.MOVE
        calls = {"n": 0}

        def once(source, target):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("a kill between two moves")
            return real(source, target)
        sweep_classes.MOVE = once
        try:
            killed = self.tick(governor).sweep
        finally:
            sweep_classes.MOVE = real
        moved = [row for row in killed["classes"]["moved"]]
        self.assertEqual(len(moved), 1, killed)
        survivor = first if moved[0]["path"] == str(second) else second
        self.assertTrue(survivor.is_dir(), killed)
        after = self.tick(governor).sweep["classes"]
        self.assertFalse(survivor.is_dir(), "the second tick did not finish the sweep")
        paths = [row["path"] for row in moved + after["moved"]]
        self.assertEqual(sorted(paths), sorted([str(first), str(second)]),
                         "an entry was moved twice: %s" % (paths,))
        for row in moved + after["moved"]:
            self.assertTrue(Path(row["trash"]).is_dir(),
                            "a move was withdrawn: %s" % (row,))


if __name__ == "__main__":
    unittest.main()
