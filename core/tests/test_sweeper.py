#!/usr/bin/env python3
"""core/sweeper.py: class caps, TTL, leases and `\\?\\` long paths (STO-1).

Every fixture is a temporary tree this test creates; the sweeper is never run
against a real folder. The long-path fixture is built here, beyond MAX_PATH, and
removed through the extended path prefix.
"""
import importlib.util
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "sweeper.py"


def load():
    spec = importlib.util.spec_from_file_location("_sweeper_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def extended(path):
    """The Windows extended-length form, for the fixture and the assertions."""
    text = os.path.abspath(str(path))
    if os.name != "nt":
        return text
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def long_tree(base, depth=40):
    """A directory nested beyond MAX_PATH; created through the extended path.

    Returns the first level under base (the entry a sweep sees) and the leaf.
    """
    path = Path(base)
    first = None
    for i in range(depth):
        path = path / f"d{i:05d}"
        if first is None:
            first = path
    os.makedirs(extended(path), exist_ok=True)
    target = path / "leaf.txt"
    with open(extended(target), "w", encoding="utf-8") as handle:
        handle.write("leaf")
    return first, target


def age(path, days):
    stamp = time.time() - days * 86400
    os.utime(extended(path), (stamp, stamp))


class SweeperCase(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.paths = load_paths()
        self.tmp = Path(tempfile.mkdtemp(prefix="sweeper-"))
        self.root = self.tmp / "cache"
        self.root.mkdir()
        # The sweeper only touches a declared ephemeral class root, so the
        # cache class is pointed at this test's temp tree.
        self._saved = os.environ.get("BVH_PATH_CACHE")
        os.environ["BVH_PATH_CACHE"] = str(self.root)

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("BVH_PATH_CACHE", None)
        else:
            os.environ["BVH_PATH_CACHE"] = self._saved
        # Long-path fixtures need the extended prefix to go away.
        try:
            shutil.rmtree(extended(self.tmp), ignore_errors=False)
        except OSError:
            subprocess_force_remove(self.tmp)

    def entry(self, name, content="x" * 40, days=0):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if days:
            age(path, days)
        return path

    def sweep(self, **kwargs):
        return self.mod.sweep(self.mod.assert_sweepable(self.root), **kwargs)


def load_paths():
    spec = importlib.util.spec_from_file_location(
        "_sweeper_paths", ROOT / "core" / "paths.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_junction(link, target):
    """A real NTFS junction: no privilege needed, and islink() says False."""
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


def subprocess_force_remove(path):
    import subprocess
    subprocess.run(["cmd", "/c", "rd", "/s", "/q", extended(path)],
                   capture_output=True)


class TtlTest(SweeperCase):
    def test_a_young_entry_within_ttl_is_kept(self):
        kept = self.entry("fresh", days=1)
        report = self.sweep(ttl_s=7 * 86400)
        self.assertTrue(kept.exists())
        self.assertEqual(report["removed"], [])
        self.assertEqual(report["exit_code"], 0)

    def test_an_old_entry_is_swept(self):
        old = self.entry("stale", days=8)
        report = self.sweep(ttl_s=7 * 86400)
        self.assertFalse(old.exists())
        self.assertEqual(len(report["removed"]), 1)
        self.assertEqual(report["removed"][0]["reason"], "ttl")
        self.assertEqual(report["exit_code"], 0)

    def test_an_expired_lease_is_swept_and_a_live_one_kept(self):
        now = time.time()
        dead = self.entry("lease-dead", days=0)
        live = self.entry("lease-live", days=0)
        report = self.sweep(
            ttl_s=7 * 86400, now=now,
            leases={"lease-dead": now - 60, "lease-live": now + 3600})
        self.assertFalse(dead.exists())
        self.assertTrue(live.exists())
        self.assertEqual([r["reason"] for r in report["removed"]], ["lease_expired"])

    def test_a_protected_path_is_never_removed(self):
        protected = self.entry("cited-evidence", days=30)
        other = self.entry("junk", days=30)
        report = self.sweep(ttl_s=7 * 86400, protect=[protected])
        self.assertTrue(protected.exists())
        self.assertFalse(other.exists())
        self.assertEqual([r["path"] for r in report["removed"]], [str(other)])


class CapTest(SweeperCase):
    def test_a_root_over_its_cap_is_brought_under_it_oldest_first(self):
        first = self.entry("oldest", content="a" * 40, days=3)
        second = self.entry("middle", content="b" * 40, days=2)
        newest = self.entry("newest", content="c" * 40, days=1)
        report = self.sweep(ttl_s=7 * 86400, cap=100)
        self.assertEqual([r["path"] for r in report["removed"]], [str(first)])
        self.assertTrue(second.exists() and newest.exists())
        self.assertFalse(report["over_cap_after_plan"])
        self.assertEqual(report["usage_after"] <= 100, True)

    def test_a_root_that_cannot_be_brought_under_reports_it(self):
        self.entry("only", content="a" * 400, days=1)
        report = self.sweep(ttl_s=7 * 86400, cap=100,
                                protect=[self.root / "only"])
        self.assertTrue(report["over_cap_after_plan"])
        self.assertEqual(report["removed"], [])

    def test_usage_counts_nested_bytes(self):
        self.entry("a/b/c", content="z" * 128, days=1)
        self.assertGreaterEqual(self.mod.usage_bytes(self.root)[0], 128)


class LongPathTest(SweeperCase):
    def test_a_path_beyond_max_path_is_swept(self):
        top, leaf = long_tree(self.root)
        self.assertGreater(len(str(extended(leaf))), 260)
        age(top, 30)
        report = self.sweep(ttl_s=7 * 86400)
        self.assertEqual(report["exit_code"], 0, report)
        self.assertFalse(os.path.exists(extended(top)))
        self.assertEqual(len(report["removed"]), 1)

    def test_an_undeletable_long_path_fails_the_sweep_with_a_count(self):
        top, leaf = long_tree(self.root)
        age(top, 30)
        os.chmod(extended(leaf), 0o444)  # read-only: DeleteFileW refuses
        try:
            report = self.sweep(ttl_s=7 * 86400)
            self.assertEqual(report["exit_code"], 1)
            self.assertTrue(report["failed"], report)
            self.assertTrue(os.path.exists(extended(top)))
            self.assertTrue(any(str(top) == item["path"] for item in report["failed"]))
        finally:
            # Restore before teardown so the fixture can be removed.
            os.chmod(extended(leaf), 0o666)


class ReportShapeTest(SweeperCase):
    def test_the_report_names_everything_it_did(self):
        self.entry("stale", days=9)
        report = self.sweep(ttl_s=7 * 86400)
        for key in ("root", "cap", "ttl_s", "usage_before", "usage_after",
                    "removed", "failed", "kept", "over_cap_after_plan", "exit_code"):
            self.assertIn(key, report, key)
        self.assertEqual(self.sweep(ttl_s=86400)["exit_code"], 0)

    def test_every_class_has_a_cap(self):
        for cls in ("wt", "cache", "session"):
            self.assertIn(cls, self.mod.CLASS_CAPS)
        self.assertEqual(self.mod.CLASS_CAPS["wt"], 30 * 1024 ** 3)
        self.assertEqual(self.mod.CLASS_CAPS["cache"], 5 * 1024 ** 3)
        self.assertEqual(self.mod.CLASS_CAPS["session"], 5 * 1024 ** 3)

    def test_long_path_helper_adds_the_prefix_once(self):
        path = self.tmp / "x"
        once = self.mod.extended_path(path)
        self.assertEqual(self.mod.extended_path(once), once)
        if os.name == "nt":
            self.assertTrue(once.startswith("\\\\?\\"))


class ReparsePointTest(SweeperCase):
    """Round-3 blocker: a junction is not a symlink to os.path.islink, so a
    walk descended into it and deleted a sibling folder's files."""

    def setUp(self):
        super().setUp()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.precious = self.outside / "precious.txt"
        self.precious.write_text("do not delete\n" * 100, encoding="utf-8")

    def test_a_junction_entry_is_removed_as_a_link_and_its_target_survives(self):
        nested = self.root / "old"
        nested.mkdir()
        make_junction(nested / "j", self.outside)
        make_junction(self.root / "topj", self.outside)
        self.assertTrue(self.mod.is_reparse_point(self.root / "topj"))
        self.assertFalse(self.mod.is_reparse_point(self.outside))
        report = self.sweep(ttl_s=-1)
        self.assertEqual(report["exit_code"], 0, report)
        self.assertTrue(self.precious.is_file(), "the junction's target was deleted")
        self.assertFalse(os.path.lexists(extended(self.root / "topj")))
        self.assertFalse(os.path.lexists(extended(nested / "j")))
        self.assertEqual(len(report["removed"]), 2)

    def test_usage_does_not_count_through_a_junction(self):
        make_junction(self.root / "big", self.outside)
        size, failures = self.mod.usage_bytes(self.root)
        self.assertEqual(failures, 0)
        self.assertLess(size, len(self.precious.read_bytes()) * 100,
                        "usage counted the junction target's bytes")

    def test_a_junction_never_followed_outranks_the_old_walk(self):
        """Control: without the reparse check the walk would delete through it."""
        nested = self.root / "old"
        nested.mkdir()
        make_junction(nested / "j", self.outside)
        inode_before = self.precious.stat().st_mtime_ns
        self.sweep(ttl_s=-1)
        self.assertEqual(self.precious.stat().st_mtime_ns, inode_before)


class RootGuardTest(SweeperCase):
    """A sweep refuses a root that is not a declared ephemeral class root."""

    def test_a_root_that_is_not_a_class_root_is_refused(self):
        other = self.tmp / "other"
        other.mkdir()
        with self.assertRaises(self.mod.SweepRefused) as ctx:
            self.mod.sweep(other, ttl_s=-1)
        self.assertIn("not_a_class_root", str(ctx.exception))

    def test_a_drive_root_is_refused(self):
        with self.assertRaises(self.mod.SweepRefused) as ctx:
            self.mod.assert_sweepable(Path(os.path.splitdrive(str(self.tmp))[0] + os.sep))
        self.assertIn("not_a_class_root", str(ctx.exception))

    def test_a_cloud_synced_class_root_is_refused(self):
        cloud = self.tmp / "OneDrive - Org" / "cache"
        cloud.mkdir(parents=True)
        old = os.environ.get("BVH_PATH_CACHE")
        os.environ["BVH_PATH_CACHE"] = str(cloud)
        try:
            with self.assertRaises(self.mod.SweepRefused) as ctx:
                self.mod.sweep(cloud, ttl_s=-1)
            self.assertIn("cloud_synced", str(ctx.exception))
        finally:
            if old is None:
                os.environ.pop("BVH_PATH_CACHE", None)
            else:
                os.environ["BVH_PATH_CACHE"] = old

    def test_a_class_root_that_contains_another_declared_root_is_refused(self):
        old_root = os.environ.get("BVH_ROOT")
        old_cache = os.environ.get("BVH_PATH_CACHE")
        os.environ["BVH_ROOT"] = str(self.root / "harness")
        os.environ["BVH_PATH_CACHE"] = str(self.root)
        try:
            with self.assertRaises(self.mod.SweepRefused) as ctx:
                self.mod.sweep(self.root, ttl_s=-1)
            self.assertIn("contains_declared_root", str(ctx.exception))
        finally:
            for key, value in (("BVH_ROOT", old_root), ("BVH_PATH_CACHE", old_cache)):
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_the_four_class_roots_are_the_sweepable_ones(self):
        self.assertEqual(set(self.mod.SWEEPABLE_CLASSES),
                         {"wt", "cache", "sessions", "sandbox"})


class PartialMeasurementTest(SweeperCase):
    """Round-3 finding: a cap decision on a partial measurement is a guess."""

    def test_a_measure_failure_skips_the_cap_decision_and_says_so(self):
        from unittest import mock
        self.entry("big", content="a" * 400, days=1)
        real = self.mod.usage_bytes

        def weak(path):
            size, failures = real(path)
            return size, failures + 1

        with mock.patch.object(self.mod, "usage_bytes", weak):
            report = self.sweep(ttl_s=7 * 86400, cap=100)
        self.assertEqual(report["cap_skipped"], "measure_failures")
        self.assertFalse(report["over_cap_after_plan"])
        self.assertEqual(report["removed"], [])


if __name__ == "__main__":
    unittest.main()
