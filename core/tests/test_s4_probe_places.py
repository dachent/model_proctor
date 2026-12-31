#!/usr/bin/env python3
"""L-4: a probe finds out by doing, below the environment handed in.

`probe_access` asked `os.access(W_OK)`, which on Windows checks the DOS
read-only attribute and not NTFS ACLs: a directory locked with `icacls /deny`
was reported `possible` while a real write was refused. And `_pip_user_site`
and `_npm_prefix` ignored the environment handed in, so an in-process
`probe_channels(environ)` probed the real user profile.

The probe now creates and removes a file of its own in the place, only below the
roots the handed-in environment names; a place the harness never writes answers
`not measured`, and a missing root is not an attempt.

Run: python -m unittest discover -s core/tests -p "test_s4_probe_places.py" -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import paths  # noqa: E402


def environment(folder):
    """Every folder the probe reads, named by the environment handed in."""
    folder = Path(folder)
    names = ("home", "appdata", "state", "custody", "gov", "scratch", "kimi",
             "claude", "tools", "skills", "usersite", "npm")
    for name in names:
        (folder / name).mkdir(parents=True, exist_ok=True)
    return {
        "HOME": str(folder / "home"),
        "USERPROFILE": str(folder / "home"),
        "APPDATA": str(folder / "appdata"),
        "PYTHONUSERBASE": str(folder / "usersite"),
        "BVH_PATH_STATE": str(folder / "state"),
        "BVH_PATH_CUSTODY": str(folder / "custody"),
        "BVH_PATH_GOV": str(folder / "gov"),
        "BVH_PATH_SCRATCH": str(folder / "scratch"),
        "BVH_PATH_KIMI_HOME": str(folder / "kimi"),
        "BVH_PATH_CLAUDE_HOME": str(folder / "claude"),
        "BVH_PATH_TOOLS": str(folder / "tools"),
        "BVH_PATH_SKILLS": str(folder / "skills"),
    }


def by_channel(records):
    return {one["channel"]: one for one in records}


class Places(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="s4-places-")
        self.addCleanup(self.holder.cleanup)
        self.folder = Path(self.holder.name)
        self.env = environment(self.folder)

    def test_every_folder_comes_from_the_environment_handed_in(self):
        records = paths.probe_channels(self.env)
        for one in records:
            target = os.path.abspath(one["target"])
            self.assertEqual(os.path.commonpath([target, str(self.folder)]),
                             str(self.folder),
                             "%s probed outside the handed-in environment: %s"
                             % (one["channel"], target))
        real = os.path.expanduser("~")
        for one in records:
            self.assertNotIn(os.path.normcase(real).lower(),
                             os.path.normcase(one["target"]).lower(), one)

    def test_a_place_that_refuses_the_write_is_refused(self):
        """The reader's ACL: a real write is refused where os.access said yes."""
        user = os.environ.get("USERNAME") or os.environ.get("USER")
        self.assertTrue(user, "no USERNAME to set the deny ACE for")
        locked = self.folder / "claude"
        deny = ["icacls", str(locked), "/deny",
                "%s:(OI)(CI)(W,WD,AD,DC)" % (user,)]
        done = subprocess.run(deny, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        def restore():
            subprocess.run(["icacls", str(locked), "/remove:d", user],
                           capture_output=True, text=True, timeout=120)
        self.addCleanup(restore)
        records = by_channel(paths.probe_channels(self.env))
        claude = records["claude"]
        self.assertTrue(claude["write_attempted"], claude)
        self.assertEqual(claude["outcome"], "refused", claude)

    def test_where_trying_is_not_allowed_the_answer_is_not_measured(self):
        records = by_channel(paths.probe_channels(self.env))
        for channel in ("global-claude-md", "global-agents-md", "tools",
                        "pip-user-site", "npm-prefix"):
            one = records[channel]
            self.assertFalse(one["write_attempted"], one)
            self.assertEqual(one["outcome"], "unknown", one)
            self.assertIn("not measured", one["detail"], one)

    def test_a_missing_scratch_is_not_an_attempt(self):
        self.env["BVH_PATH_SCRATCH"] = str(self.folder / "no-such-scratch")
        records = by_channel(paths.probe_channels(self.env))
        python_c = records["python-c"]
        self.assertFalse(python_c["write_attempted"], python_c)
        self.assertEqual(python_c["outcome"], "unknown", python_c)
        self.assertIn("scratch", python_c["detail"], python_c)

    def test_the_probe_leaves_nothing_behind_and_a_second_run_is_clean(self):
        before = sorted(str(one) for one in self.folder.rglob("*"))
        paths.probe_channels(self.env)
        paths.probe_channels(self.env)
        after = sorted(str(one) for one in self.folder.rglob("*"))
        leftovers = [one for one in after
                     if paths.PROBE_PREFIX in Path(one).name]
        self.assertEqual(leftovers, [], "the probe left files behind")
        self.assertEqual(sorted(set(after) - set(before)), [],
                         "the probe created a file it did not remove")


if __name__ == "__main__":
    unittest.main()
