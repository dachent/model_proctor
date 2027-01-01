#!/usr/bin/env python3
"""r49 (STO-1#2, #3, #4, #6): `ops probes` runs the one transport probe.

Plan 3.1 asks the channels a lane can reach to be probed and recorded:
`python -c`, the Kimi and Claude rule files, the tools root, the pip user site
and the npm prefix. `core/paths.probe_channels` is that probe, and no shipped
command called it. The shipped `ops.py probes` now does, and it leaves nothing
behind: the one executed write is in scratch and its file is removed; every
global location is a read-only access check, named as such.

The environment is an empty user folder (HOME/USERPROFILE/APPDATA and every
`BVH_PATH_*` root under one temp folder), so nothing here reads or touches the
login's own files.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_s4_probes.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))

import paths  # noqa: E402

OPS = PKG / "ops.py"

#: The channels `paths.probe_channels` answers (plan 3.1's reachable transports).
CHANNELS = ("python-c", "claude", "kimi", "global-claude-md",
            "global-agents-md", "tools", "pip-user-site", "npm-prefix")


def tree(root):
    root = Path(root)
    for name in ("state", "custody", "gov", "scratch", "tools", "home",
                 "usersite", "kimi", "claude"):
        (root / name).mkdir(parents=True, exist_ok=True)
    return root


def environ(root):
    root = Path(root)
    return {"HOME": str(root / "home"), "USERPROFILE": str(root / "home"),
            "APPDATA": str(root / "home" / "AppData"),
            "PYTHONUSERBASE": str(root / "usersite"),
            "BVH_PATH_STATE": str(root / "state"),
            "BVH_PATH_CUSTODY": str(root / "custody"),
            "BVH_PATH_GOV": str(root / "gov"),
            "BVH_PATH_SCRATCH": str(root / "scratch"),
            "BVH_PATH_TOOLS": str(root / "tools"),
            "BVH_PATH_KIMI_HOME": str(root / "kimi"),
            "BVH_PATH_CLAUDE_HOME": str(root / "claude"),
            "PYTHONIOENCODING": "utf-8"}


class Probes(unittest.TestCase):
    def run_probes(self, root):
        env = dict(os.environ, **environ(root))
        return subprocess.run([sys.executable, str(OPS), "probes",
                               "--state", str(Path(root) / "state"),
                               "--no-stop"],
                              cwd=str(root), env=env, capture_output=True,
                              text=True, timeout=300)

    def test_the_reachable_transports_are_probed_and_recorded(self):
        with tempfile.TemporaryDirectory(prefix="s4-probes-") as tmp:
            root = tree(tmp)
            done = self.run_probes(root)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            report = json.loads(done.stdout)
            names = [row["name"] for row in report["rows"]]
            for channel in CHANNELS:
                self.assertIn(channel, names,
                              "the shipped command did not probe %r" % channel)
            recorded = json.loads(
                (Path(root) / "state" / "probes.json").read_text(
                    encoding="utf-8"))
            by_name = {row["channel"]: row for row in recorded["channels"]}
            for channel in CHANNELS:
                statements = by_name[channel]["statements"]
                for word in ("refused", "deviation_observable", "attributable"):
                    self.assertTrue(statements.get(word),
                                    "%s has no %r statement" % (channel, word))

    def test_the_probe_leaves_nothing_behind(self):
        """Every write it makes is removed: the empty folder holds no probe file."""
        with tempfile.TemporaryDirectory(prefix="s4-probes-clean-") as tmp:
            root = tree(tmp)
            before = sorted(str(one) for one in Path(root).rglob("*"))
            done = self.run_probes(root)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            after = sorted(str(one) for one in Path(root).rglob("*"))
            leftover = [one for one in after
                        if paths.PROBE_PREFIX in Path(one).name]
            self.assertEqual(leftover, [], "the probe left files behind")
            # the record itself is the only new file, and only under state/
            new = sorted(set(after) - set(before))
            self.assertTrue(all("probes.json" in one for one in new),
                            "files the probe did not need: %r" % (new,))

    def test_a_write_that_succeeds_is_recorded_possible_not_refused(self):
        with tempfile.TemporaryDirectory(prefix="s4-probes-out-") as tmp:
            root = tree(tmp)
            done = self.run_probes(root)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            recorded = json.loads(
                (Path(root) / "state" / "probes.json").read_text(
                    encoding="utf-8"))
            by_name = {row["channel"]: row for row in recorded["channels"]}
            python_c = by_name["python-c"]
            self.assertEqual(python_c["outcome"], "possible")
            self.assertTrue(python_c["write_attempted"])
            self.assertFalse(python_c["enforced"],
                             "a write that succeeded is not an enforced control")
            # the global locations are read-only checks and say so
            for channel in ("global-agents-md", "tools", "npm-prefix"):
                self.assertFalse(by_name[channel]["write_attempted"],
                                 "%s attempted a write" % channel)


if __name__ == "__main__":
    unittest.main()
