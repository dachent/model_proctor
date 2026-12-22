#!/usr/bin/env python3
"""core/skill_pins.py: the pinned Superpowers skills a child home gets, per role
(RUN-4, 5.1 R031-R037 row).

Seeding happens into temporary child homes only. The source tree is a fixture,
so the test does not depend on the workstation's installed plugin; the real
plugin is read (read-only) for the lock and for the lane's own record.
"""
import hashlib
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "skill_pins.py"

SKILL_BODY = """---
name: {name}
description: fixture skill {name}
---
# {name}

A fixture skill body.
"""


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_hash(directory):
    """The lock's whole-tree hash, computed here independently of the module."""
    digest = hashlib.sha256()
    entries = []
    for dirpath, _dirs, names in os.walk(directory):
        for name in names:
            path = Path(dirpath) / name
            entries.append((str(path.relative_to(directory)).replace(os.sep, "/"),
                            sha256(path)))
    for rel, sha in sorted(entries):
        digest.update(rel.encode("utf-8"))
        digest.update(bytes([0]))
        digest.update(sha.encode("utf-8"))
        digest.update(bytes([10]))
    return digest.hexdigest()


def load():
    spec = importlib.util.spec_from_file_location("_skill_pins_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PinsCase(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="skill-pins-"))
        self.source = self.tmp / "source"
        self.skills = {}
        for name in ("test-driven-development", "systematic-debugging",
                     "verification-before-completion", "requesting-code-review"):
            skill_dir = self.source / name
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(SKILL_BODY.format(name=name),
                                                encoding="utf-8")
            self.skills[name] = {
                "sha256": sha256(skill_dir / "SKILL.md"),
                "tree_sha256": tree_hash(skill_dir),
            }
        self.pins = {
            "roles": {
                "worker": ["test-driven-development", "systematic-debugging",
                           "verification-before-completion"],
                "verifier": ["verification-before-completion",
                             "requesting-code-review"],
            },
            "skills": self.skills,
        }
        self.home = self.tmp / "home"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class SeedTest(PinsCase):
    def test_the_worker_home_gets_the_worker_pins(self):
        record = self.mod.seed(self.home, "worker", source=self.source, pins=self.pins)
        self.assertEqual(record["role"], "worker")
        self.assertEqual(sorted(record["skills"]),
                         sorted(self.pins["roles"]["worker"]))
        for name in self.pins["roles"]["worker"]:
            self.assertTrue((self.home / "skills" / name / "SKILL.md").is_file(), name)
        self.assertFalse((self.home / "skills" / "requesting-code-review").exists())

    def test_the_verifier_home_gets_the_verifier_pins(self):
        record = self.mod.seed(self.home, "verifier", source=self.source, pins=self.pins)
        self.assertEqual(sorted(record["skills"]),
                         sorted(self.pins["roles"]["verifier"]))

    def test_the_seed_record_names_the_source_hashes(self):
        record = self.mod.seed(self.home, "worker", source=self.source, pins=self.pins)
        for name in record["skills"]:
            self.assertEqual(record["hashes"][name]["sha256"],
                             self.skills[name]["sha256"])
            self.assertEqual(record["hashes"][name]["tree_sha256"],
                             self.skills[name]["tree_sha256"])
        # And what landed is the same bytes, read back.
        for name in record["skills"]:
            self.assertEqual(sha256(self.home / "skills" / name / "SKILL.md"),
                             self.skills[name]["sha256"])

    def test_a_second_seed_replaces_the_pinned_set(self):
        self.mod.seed(self.home, "worker", source=self.source, pins=self.pins)
        harder = dict(self.pins)
        harder["roles"] = {"worker": ["requesting-code-review"]}
        record = self.mod.seed(self.home, "worker", source=self.source, pins=harder)
        self.assertEqual(record["skills"], ["requesting-code-review"])
        self.assertFalse((self.home / "skills" / "systematic-debugging").exists())

    def test_an_unknown_role_is_refused(self):
        with self.assertRaises(self.mod.PinRefused) as ctx:
            self.mod.seed(self.home, "reviewer", source=self.source, pins=self.pins)
        self.assertIn("role_not_pinned", str(ctx.exception))
        self.assertFalse((self.home / "skills").exists())

    def test_a_drifted_source_is_refused_and_nothing_is_copied(self):
        drifted = self.pins
        drifted["skills"] = dict(self.skills)
        drifted["skills"]["systematic-debugging"] = {
            "sha256": "0" * 64, "tree_sha256": "0" * 64}
        with self.assertRaises(self.mod.PinRefused) as ctx:
            self.mod.seed(self.home, "worker", source=self.source, pins=drifted)
        self.assertIn("pin_mismatch:systematic-debugging", str(ctx.exception))
        self.assertFalse((self.home / "skills").exists())

    def test_a_changed_body_file_is_caught_by_the_tree_hash(self):
        with open(self.source / "test-driven-development" / "extra.md", "w",
                  encoding="utf-8") as handle:
            handle.write("a changed body file")

        with self.assertRaises(self.mod.PinRefused) as ctx:
            self.mod.seed(self.home, "worker", source=self.source, pins=self.pins)
        self.assertIn("pin_tree_mismatch:test-driven-development",
                      str(ctx.exception))
        self.assertFalse((self.home / "skills").exists())

    def test_a_lock_without_a_tree_hash_is_refused(self):
        no_tree = {"roles": {"worker": ["test-driven-development"]},
                   "skills": {"test-driven-development": {"sha256": "a" * 64}}}
        with self.assertRaises(self.mod.PinRefused) as ctx:
            self.mod.load_pins({"pins": no_tree})
        self.assertIn("pins_invalid", str(ctx.exception))

    def test_the_seed_record_names_both_hashes(self):
        record = self.mod.seed(self.home, "worker", source=self.source, pins=self.pins)
        for name, entry in record["hashes"].items():
            self.assertEqual(entry["sha256"], self.skills[name]["sha256"])
            self.assertEqual(entry["tree_sha256"], self.skills[name]["tree_sha256"])

    def test_a_missing_skill_source_is_refused(self):
        shutil.rmtree(self.source / "systematic-debugging")
        with self.assertRaises(self.mod.PinRefused) as ctx:
            self.mod.seed(self.home, "worker", source=self.source, pins=self.pins)
        self.assertIn("source_missing", str(ctx.exception))
        self.assertFalse((self.home / "skills").exists())

    def test_a_role_with_an_empty_pin_list_is_refused(self):
        empty = {"roles": {"worker": []}, "skills": self.skills}
        with self.assertRaises(self.mod.PinRefused) as ctx:
            self.mod.seed(self.home, "worker", source=self.source, pins=empty)
        self.assertIn("no_pins_for_role", str(ctx.exception))


class LockPinsTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="skill-pins-lock-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pins_load_from_a_lock_file(self):
        lock = {"pins": {"engine": "secret-engine/v1",
                         "roles": {"worker": ["a"]},
                         "skills": {"a": {"sha256": "b" * 64,
                                          "tree_sha256": "c" * 64}}}}
        path = self.tmp / "versions.lock.json"
        path.write_text(json.dumps(lock), encoding="utf-8")
        pins = self.mod.load_pins(json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(pins["roles"]["worker"], ["a"])

    def test_a_lock_without_pins_is_refused(self):
        with self.assertRaises(self.mod.PinRefused) as ctx:
            self.mod.load_pins({"schema": "bvh.versions/v1", "components": {}})
        self.assertIn("pins_missing", str(ctx.exception))

    def test_the_source_default_is_derived_from_the_skills_root(self):
        root = Path(r"C:\Users\x\.kimi-code\skills")
        self.assertEqual(
            self.mod.default_source(root),
            Path(r"C:\Users\x\.kimi-code\plugins\managed\superpowers\skills"))


if __name__ == "__main__":
    unittest.main()
