#!/usr/bin/env python3
"""L-7: one probe surface names every transport, wherever it is printed.

`gov/probes.py --no-stop` printed only the four local channels, `core/paths.py
--probe` printed only the root records, and `views.probe_rows` listed the old
nine names when no record existed, so the eight transport channels were visible
only in `ops probes`. `ops.py probes --roots-json` also ignored a custom
`scratch` (it ran the one executed write in the process's `BVH_PATH_SCRATCH`).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_s4_probe_surfaces.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT, import_package  # noqa: E402

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))

import ops  # noqa: E402
import paths  # noqa: E402
import views  # noqa: E402

PATHS_PY = REPO_ROOT / "core" / "paths.py"
GOV_PROBES = PKG / "gov" / "probes.py"
TRANSPORTS = ("python-c", "claude", "kimi", "global-claude-md",
              "global-agents-md", "tools", "pip-user-site", "npm-prefix")


def environment(folder):
    folder = Path(folder)
    for name in ("home", "appdata", "state", "custody", "gov", "scratch",
                 "alt-scratch", "kimi", "claude", "tools", "skills", "usersite"):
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
        "PYTHONIOENCODING": "utf-8",
    }


class Surfaces(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="s4-surfaces-")
        self.addCleanup(self.holder.cleanup)
        self.folder = Path(self.holder.name)
        self.env = environment(self.folder)

    def test_the_paths_cli_probe_names_the_transports(self):
        done = subprocess.run(
            [sys.executable, str(PATHS_PY), "--probe", "--no-global"],
            cwd=str(self.folder), env=dict(os.environ, **self.env),
            capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        payload = json.loads(done.stdout)
        names = {one.get("channel") for one in payload if one.get("channel")}
        for channel in TRANSPORTS:
            self.assertIn(channel, names,
                          "paths.py --probe did not name %r" % (channel,))

    def test_the_gov_probes_cli_names_the_transports(self):
        roots = self.folder / "roots.json"
        roots.write_text(json.dumps({
            "state": self.env["BVH_PATH_STATE"],
            "custody": self.env["BVH_PATH_CUSTODY"],
            "gov": self.env["BVH_PATH_GOV"]}), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(GOV_PROBES), "--no-stop", "--roots", str(roots)],
            cwd=str(self.folder), env=dict(os.environ, **self.env),
            capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        recorded = json.loads(done.stdout)
        names = [one["channel"] for one in recorded["channels"]]
        for channel in TRANSPORTS:
            self.assertIn(channel, names,
                          "gov/probes.py did not name %r" % (channel,))

    def test_the_view_names_the_transports_without_a_record(self):
        rows = views.probe_rows(self.folder / "state")
        names = {one["name"] for one in rows}
        for channel in TRANSPORTS:
            self.assertIn(channel, names,
                          "views.probe_rows did not name %r" % (channel,))

    def test_ops_probes_honours_the_roots_scratch(self):
        alt = self.folder / "alt-scratch"
        with mock.patch.dict(os.environ, self.env):
            ops.probes(self.folder / "state", roots={
                "state": self.env["BVH_PATH_STATE"],
                "custody": self.env["BVH_PATH_CUSTODY"],
                "gov": self.env["BVH_PATH_GOV"],
                "scratch": str(alt)}, stop=None)
        recorded = json.loads(
            (Path(self.env["BVH_PATH_STATE"]) / "probes.json").read_text(
                encoding="utf-8"))
        python_c = [one for one in recorded["channels"]
                    if one["channel"] == "python-c"][0]
        self.assertTrue(
            os.path.commonpath([os.path.abspath(python_c["target"]),
                                str(alt)]) == str(alt),
            "the executed write ran in %s, not the roots' scratch %s"
            % (python_c["target"], alt))


if __name__ == "__main__":
    unittest.main()
