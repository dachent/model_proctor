#!/usr/bin/env python3
"""L-3: the five launch/lease seeds are live on a clean runner (their own machine).

The seeds for `ctl-run-1-preflight-lock`, the two launch-gate controls and the
two run-lease controls asked `preflight.observe_all()` about the *host* machine:
a runner with no Kimi Desktop app, no Superpowers plugin and no `C:\\Tools`
answered `seed_measured_unreadable`, so the five controls were live only on the
developer's workstation. The seed now plants its own `kimi_home`, skills root
and `tools` under its seed tree (the `paths` the child's run reads) and measures
**those**; a clean runner needs nothing installed.

The node is the shipped command, run with an empty user profile and every
`BVH_PATH_*` root pointed into a temp folder. Red at the base: all five exited
1 with `seed_measured_unreadable`.

Run: python -m unittest discover -s core/tests -p "test_s4_seed_machine.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEED_RUNNER = ROOT / "core" / "seed_runner.py"
SEEDS = (
    "ctl-run-1-preflight-lock",
    "ctl-run-1-launch-gate",
    "ctl-run-1-surface-without-producer",
    "ctl-sto-2-run-ttl",
    "ctl-sto-2-run-child-exit",
)


def clean_environment(folder):
    """An empty user profile and every `BVH_PATH_*` root in a temp folder."""
    folder = Path(folder)
    home = folder / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    for name in list(env):
        if name.startswith("BVH_PATH_") or name in (
                "BVH_ROOT", "MODEL_PROCTOR_SCRATCH", "MODEL_PROCTOR_LOOP_ROOT"):
            env.pop(name, None)
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(folder / "appdata"),
        "LOCALAPPDATA": str(folder / "localappdata"),
        "PYTHONUSERBASE": str(folder / "usersite"),
        # a clean runner's C:\Tools has no gitleaks; the seed must not need it
        "BVH_PATH_TOOLS": str(folder / "tools"),
        "BVH_PATH_KIMI_HOME": str(folder / "kimi"),
        "BVH_PATH_SKILLS": str(folder / "skills"),
        "PYTHONIOENCODING": "utf-8",
    })
    return env


class CleanRunner(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="s4-clean-")
        self.addCleanup(self.holder.cleanup)
        self.folder = Path(self.holder.name)

    def run_control(self, control):
        env = clean_environment(self.folder / control)
        done = subprocess.run(
            [sys.executable, str(SEED_RUNNER), "--only", control, "--json"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=900)
        report = json.loads(done.stdout or "{}")
        rows = [row for row in report.get("results") or []
                if row.get("id") == control]
        self.assertEqual(done.returncode, 0,
                         (report, done.stderr[-1500:]))
        self.assertTrue(report.get("ok"), report)
        self.assertEqual(len(rows), 1, report)
        row = rows[0]
        self.assertTrue(row["live"], row)
        self.assertEqual((row["seed"], row["twin"], row["at"]),
                         ("ok", "ok", "ok"), row)

    def test_ctl_run_1_preflight_lock(self):
        self.run_control("ctl-run-1-preflight-lock")

    def test_ctl_run_1_launch_gate(self):
        self.run_control("ctl-run-1-launch-gate")

    def test_ctl_run_1_surface_without_producer(self):
        self.run_control("ctl-run-1-surface-without-producer")

    def test_ctl_sto_2_run_ttl(self):
        self.run_control("ctl-sto-2-run-ttl")

    def test_ctl_sto_2_run_child_exit(self):
        self.run_control("ctl-sto-2-run-child-exit")


if __name__ == "__main__":
    unittest.main()
