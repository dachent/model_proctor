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
        self.tmp = Path(tempfile.mkdtemp(prefix="sweeper-"))
        self.root = self.tmp / "cache"
        self.root.mkdir()

    def tearDown(self):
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


def subprocess_force_remove(path):
    import subprocess
    subprocess.run(["cmd", "/c", "rd", "/s", "/q", extended(path)],
                   capture_output=True)


class TtlTest(SweeperCase):
    def test_a_young_entry_within_ttl_is_kept(self):
        kept = self.entry("fresh", days=1)
        report = self.mod.sweep(self.root, ttl_s=7 * 86400)
        self.assertTrue(kept.exists())
        self.assertEqual(report["removed"], [])
        self.assertEqual(report["exit_code"], 0)

    def test_an_old_entry_is_swept(self):
        old = self.entry("stale", days=8)
        report = self.mod.sweep(self.root, ttl_s=7 * 86400)
        self.assertFalse(old.exists())
        self.assertEqual(len(report["removed"]), 1)
        self.assertEqual(report["removed"][0]["reason"], "ttl")
        self.assertEqual(report["exit_code"], 0)

    def test_an_expired_lease_is_swept_and_a_live_one_kept(self):
        now = time.time()
        dead = self.entry("lease-dead", days=0)
        live = self.entry("lease-live", days=0)
        report = self.mod.sweep(
            self.root, ttl_s=7 * 86400, now=now,
            leases={"lease-dead": now - 60, "lease-live": now + 3600})
        self.assertFalse(dead.exists())
        self.assertTrue(live.exists())
        self.assertEqual([r["reason"] for r in report["removed"]], ["lease_expired"])

    def test_a_protected_path_is_never_removed(self):
        protected = self.entry("cited-evidence", days=30)
        other = self.entry("junk", days=30)
        report = self.mod.sweep(self.root, ttl_s=7 * 86400,
                                protect=[protected])
        self.assertTrue(protected.exists())
        self.assertFalse(other.exists())
        self.assertEqual([r["path"] for r in report["removed"]], [str(other)])


class CapTest(SweeperCase):
    def test_a_root_over_its_cap_is_brought_under_it_oldest_first(self):
        first = self.entry("oldest", content="a" * 40, days=3)
        second = self.entry("middle", content="b" * 40, days=2)
        newest = self.entry("newest", content="c" * 40, days=1)
        report = self.mod.sweep(self.root, ttl_s=7 * 86400, cap=100)
        self.assertEqual([r["path"] for r in report["removed"]], [str(first)])
        self.assertTrue(second.exists() and newest.exists())
        self.assertFalse(report["over_cap_after_plan"])
        self.assertEqual(report["usage_after"] <= 100, True)

    def test_a_root_that_cannot_be_brought_under_reports_it(self):
        self.entry("only", content="a" * 400, days=1)
        report = self.mod.sweep(self.root, ttl_s=7 * 86400, cap=100,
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
        report = self.mod.sweep(self.root, ttl_s=7 * 86400)
        self.assertEqual(report["exit_code"], 0, report)
        self.assertFalse(os.path.exists(extended(top)))
        self.assertEqual(len(report["removed"]), 1)

    def test_an_undeletable_long_path_fails_the_sweep_with_a_count(self):
        top, leaf = long_tree(self.root)
        age(top, 30)
        os.chmod(extended(leaf), 0o444)  # read-only: DeleteFileW refuses
        try:
            report = self.mod.sweep(self.root, ttl_s=7 * 86400)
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
        report = self.mod.sweep(self.root, ttl_s=7 * 86400)
        for key in ("root", "cap", "ttl_s", "usage_before", "usage_after",
                    "removed", "failed", "kept", "over_cap_after_plan", "exit_code"):
            self.assertIn(key, report, key)
        self.assertEqual(self.mod.sweep(self.tmp / "absent", ttl_s=86400)["exit_code"], 0)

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


if __name__ == "__main__":
    unittest.main()
