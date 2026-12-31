#!/usr/bin/env python3
"""STO-1 (S4-O45): the cap pass keeps going past a kept lane (Part AL, AL-1).

Every node drives the shipped `Governor.tick()` over a temporary governor root
(the kit's own start-up path). The rule:

  * when the oldest lane in a container stays (dirty, a link, a lease below
    it), the cap pass protects it and goes on to the next lane, and a pass that
    moved something or met a lane it had not tried is repeated, until the class
    is under its cap or every entry has been tried once -- and only then is the
    class named `over_cap`.

The first node is the reader's own scenario; the second puts three kept lanes
before the clean one; the third has nothing evictable and must end, named.
"""
import os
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

GIT = gov_kit.real_git()
GIT_ENV = dict(os.environ)
GIT_ENV.update({"GIT_AUTHOR_NAME": "a fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "a fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})


def aged(path, seconds):
    moment = time.time() - seconds
    os.utime(path, (moment, moment))
    return path


def git(path, *argv):
    done = subprocess.run([GIT, "-C", str(path), *argv], capture_output=True,
                          text=True, timeout=300, env=GIT_ENV)
    if done.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(argv), done.stderr[-400:]))
    return done


def make_remote(base, name):
    remote = Path(base) / name
    done = subprocess.run([GIT, "init", "--bare", "--quiet", str(remote)],
                          capture_output=True, text=True, timeout=300,
                          env=GIT_ENV)
    if done.returncode != 0:
        raise AssertionError("git init --bare: %s" % done.stderr[-400:])
    return remote


def make_repo(path, remote=None):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "a-file").write_text("content\n", encoding="utf-8")
    git(path, "add", "a-file")
    git(path, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-qm", "the base")
    if remote is not None:
        git(path, "remote", "add", "origin", str(remote))
        git(path, "push", "-q", "origin", "HEAD")
    return path


def junction(link, target):
    """A real NTFS junction, or None when this folder cannot make one."""
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                          capture_output=True, text=True, timeout=120)
    return None if done.returncode == 0 else done.stderr


def moved_paths(report):
    return [row.get("path") for row in report.get("moved") or ()]


class CapCase(GovCase):
    """The wt class root under the governor's own area, and one tick."""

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

    def lease_lane(self, governor, lane, folder_path, tmp_dir=None):
        return governor.leases().acquire(
            "worktree", lane, "governor",
            (ifc.ProcessIdentity.current(),), 3600,
            tmp_dir=str(tmp_dir if tmp_dir is not None else folder_path))

    def sizes(self, wt, *lanes):
        total, _failures = sweeper.usage_bytes(wt)
        return (total,) + tuple(sweeper.usage_bytes(one)[0] for one in lanes)

    def over_cap_named(self, report):
        return any(row.get("code") == "over_cap" for row in report["named"])


class AL1KeptOldLane(CapCase):
    """AL-1: a kept oldest lane does not stop the cap pass."""

    def test_a_kept_old_lane_does_not_stop_the_cap(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        container = wt / "example-assignment"
        live = make_repo(container / "s7a-lane-live",
                         remote=make_remote(self.base, "r-al-live"))
        self.lease_lane(governor, "s7a/lane-live", live)
        dirty = make_repo(container / "a-dirty-old")
        (dirty / "precious.bin").write_text("x" * 60000, encoding="utf-8")
        clean = make_repo(container / "z-clean-new",
                          remote=make_remote(self.base, "r-al-clean"))
        aged(dirty, 3 * 86400)
        aged(clean, 86400)
        total, clean_size, dirty_size = self.sizes(wt, clean, dirty)
        self.assertGreater(dirty_size, clean_size, "the dirty lane is too small")
        cap = total - clean_size + 1024
        self.assertLess(cap, total, "the class is not over its cap")
        self.cap("wt", cap)
        report = self.classes_of(governor)
        self.assertTrue(live.is_dir(), report)
        self.assertTrue(dirty.is_dir(), report)
        self.assertFalse(clean.exists(), report)
        self.assertIn(str(clean), moved_paths(report), report)
        self.assertEqual(report["state"], "swept", report)
        self.assertFalse(self.over_cap_named(report), report)
        after = self.classes_of(governor)
        self.assertTrue(live.is_dir(), after)
        self.assertTrue(dirty.is_dir(), after)
        self.assertNotIn(str(clean), moved_paths(after),
                         "the entry was moved twice: %s" % (after,))


class AL1ThreeKept(CapCase):
    """AL-1: three kept lanes older than the clean one are each tried once."""

    def test_three_kept_lanes_do_not_stop_the_cap(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        container = wt / "example-assignment"
        container.mkdir(parents=True, exist_ok=True)
        outside = self.base / "outside-junc"
        outside.mkdir()
        link = container / "b-junction"
        why = junction(link, outside)
        if why is not None:
            self.skipTest("this folder cannot make a junction: %s" % why)
        dirty = make_repo(container / "a-dirty-old")
        (dirty / "precious.bin").write_text("x" * 60000, encoding="utf-8")
        sub = container / "c-subleased"
        (sub / "run_tmp").mkdir(parents=True)
        (sub / "payload.bin").write_text("x" * 60000, encoding="utf-8")
        self.lease_lane(governor, "lane-c-run", sub, tmp_dir=sub / "run_tmp")
        clean = make_repo(container / "z-clean-new",
                          remote=make_remote(self.base, "r-al-three"))
        aged(dirty, 3 * 86400)
        aged(sub, 2 * 86400)
        total, clean_size, dirty_size, sub_size = self.sizes(
            wt, clean, dirty, sub)
        self.assertGreater(dirty_size, clean_size, "the dirty lane is too small")
        self.assertGreater(sub_size, clean_size, "the subleased lane is small")
        cap = total - clean_size + 1024
        self.assertLess(cap, total, "the class is not over its cap")
        self.cap("wt", cap)
        report = self.classes_of(governor)
        self.assertTrue(os.path.lexists(link), report)
        self.assertTrue(dirty.is_dir(), report)
        self.assertTrue(sub.is_dir(), report)
        self.assertFalse(clean.exists(), report)
        self.assertIn(str(clean), moved_paths(report), report)
        self.assertEqual(report["state"], "swept", report)
        self.assertFalse(self.over_cap_named(report), report)


class AL1NothingGoes(CapCase):
    """AL-1: the loop ends when every entry was tried, and the class is named."""

    def test_a_container_with_nothing_evictable_ends_over_cap(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        container = wt / "example-assignment"
        container.mkdir(parents=True, exist_ok=True)
        outside = self.base / "outside-only"
        outside.mkdir()
        why = junction(container / "b-junction", outside)
        if why is not None:
            self.skipTest("this folder cannot make a junction: %s" % why)
        dirty = make_repo(container / "a-dirty-old")
        (dirty / "precious.bin").write_text("x" * 60000, encoding="utf-8")
        aged(dirty, 3 * 86400)
        total = self.sizes(wt)[0]
        self.cap("wt", total // 2)
        report = self.classes_of(governor)
        self.assertTrue(dirty.is_dir(), report)
        self.assertTrue(os.path.lexists(container / "b-junction"), report)
        self.assertEqual(report["moved"], [], report)
        self.assertTrue(self.over_cap_named(report), report)


if __name__ == "__main__":
    unittest.main()
