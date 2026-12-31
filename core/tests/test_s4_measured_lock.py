#!/usr/bin/env python3
"""r49: the seed runner's plant step may measure — a versions lock of this machine.

The five launch controls' clean twins used to be handed their readings through
`--observed` (the fault r49 closes). The seed half needs no such thing: an
impossible lock is refused by the shipped command's own measurement. The twin
needs a lock that fits *this* machine, and the runner writes it from
`preflight.observe_all()` — the plant step (`build_tree`) gains the one key
`measured`, never a reading typed by hand.

Red first at `7836b042`: the key is unknown, no lock is written.

Run: python -m unittest discover -s core/tests -p "test_s4_measured_lock.py" -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import preflight  # noqa: E402
import seed_runner  # noqa: E402


#: The seed's own machine (L-3): the roots its `paths` move into its tree.
PLANTED = {"kimi_home": "machine/kimi", "skills": "machine/skills",
           "tools": "machine/tools"}


def planted_env(tree, paths=None):
    env = dict(os.environ)
    for key, folder in (paths or PLANTED).items():
        env["BVH_PATH_" + key.upper()] = os.path.join(tree, *folder.split("/"))
    return env


class Planted(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s4-lock-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.spec = {"measured": {"versions.lock.json": "observed_lock"},
                     "paths": dict(PLANTED)}

    def test_the_plant_step_writes_the_lock_this_machine_states(self):
        tree = seed_runner.build_tree(str(self.tmp / "seed"), self.spec)
        lock = json.loads((Path(tree) / "versions.lock.json").read_text(
            encoding="utf-8"))
        seen = preflight.observe_all(planted_env(tree))
        self.assertTrue(Path(seen["gitleaks"]["source"]).is_relative_to(
            Path(tree)), seen["gitleaks"])
        self.assertEqual(sorted(lock["components"]), sorted(preflight.REQUIRED))
        for name in preflight.REQUIRED:
            self.assertEqual(lock["components"][name]["version"],
                             str(seen[name]["version"]),
                             "%s is not what the machine states" % name)
            self.assertEqual(preflight.check(lock, seen), [],
                             "the shipped check refuses the plant's own lock")

    def test_a_component_the_runner_cannot_read_is_held_and_named(self):
        real = preflight.observe_all

        def half_read(environ=None):
            seen = real(environ)
            seen["gitleaks"] = {"error": "no tool under the planted root"}
            return seen

        preflight.observe_all = half_read
        try:
            with self.assertRaises(seed_runner.SeedRefused) as caught:
                seed_runner.build_tree(str(self.tmp / "half"), self.spec)
        finally:
            preflight.observe_all = real
        self.assertEqual(caught.exception.code, "seed_measured_unreadable")
        self.assertIn("gitleaks", caught.exception.detail)
        self.assertFalse((self.tmp / "half" / "versions.lock.json").exists(),
                         "a lock was written over an unreadable machine")

    def test_a_second_run_settles_a_broken_lock_and_writes_one(self):
        """A crash mid-write leaves a broken file; the next run rebuilds the tree."""
        tree = seed_runner.build_tree(str(self.tmp / "again"), self.spec)
        (Path(tree) / "versions.lock.json").write_text('{"schema": "bvh.ver',
                                                       encoding="utf-8")
        tree = seed_runner.build_tree(str(self.tmp / "again"), self.spec)
        files = [str(one.relative_to(tree)) for one in Path(tree).rglob("*")
                 if one.is_file()]
        self.assertEqual(files.count("versions.lock.json"), 1, files)
        self.assertEqual(len(files), len(set(files)), files)
        lock = json.loads((Path(tree) / "versions.lock.json").read_text(
            encoding="utf-8"))
        self.assertEqual(preflight.check(lock, preflight.observe_all(
            planted_env(tree))), [])

    def test_an_unknown_measured_kind_is_refused(self):
        with self.assertRaises(seed_runner.SeedRefused) as caught:
            seed_runner.build_tree(str(self.tmp / "odd"),
                                   {"measured": {"versions.lock.json": "typed"}})
        self.assertEqual(caught.exception.code, "seed_measured_unknown")


if __name__ == "__main__":
    unittest.main()
