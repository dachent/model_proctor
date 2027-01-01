#!/usr/bin/env python3
"""r49 (RUN-1#3, RUN-5#1): the shipped commands measure, they are not told.

`core/preflight.py`, `packages/arguspilot/launch_gate.py` and
`packages/arguspilot/run_lease.py` used to take `--observed <json>`: a caller
handed in the four readings, and an impossible `versions.lock.json` then passed
(and, for `run_lease.py start`, the child ran). The option is gone; the seam is
the functions' own `observed` argument (`check`, `require_launch`, `start`), and
the commands read this machine.

A positive control needs a machine the lock matches, so these tests plant one
(`preflight_channel`): the ship's own observer reads it and the lock is written
from that same reading, so nothing is typed that the command would not measure.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_s4_measure.py" -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))

import preflight  # noqa: E402
import preflight_channel  # noqa: E402

PREFLIGHT = REPO_ROOT / "core" / "preflight.py"
LAUNCH_GATE = PKG / "launch_gate.py"
RUN_LEASE = PKG / "run_lease.py"

#: A lock and a readings document that agree with each other and with no
#: machine: the pair the old option accepted.
IMPOSSIBLE = {"schema": "bvh.versions/v1", "components": {
    "kimi_code": {"version": "99.0.0", "licence": "proprietary"},
    "superpowers": {"version": "99.0.0", "licence": "MIT"},
    "gitleaks": {"version": "99.0.0", "licence": "MIT", "sha256": None},
    "python": {"version": "99.0", "licence": "PSF-2.0"}}}
CLAIMED = {"kimi_code": {"version": "99.0.0", "sha256": None},
           "superpowers": {"version": "99.0.0", "sha256": None},
           "gitleaks": {"version": "99.0.0", "sha256": None},
           "python": {"version": "99.0.0", "sha256": None}}


def run(argv, *, cwd, env=None):
    import os
    scratch = dict(os.environ if env is None else env,
                   TEMP=str(cwd), TMP=str(cwd), TMPDIR=str(cwd),
                   PYTHONIOENCODING="utf-8")
    return subprocess.run([sys.executable, *argv], cwd=str(cwd), env=scratch,
                          capture_output=True, text=True, timeout=300)


class AReadingIsNoMeasurement(unittest.TestCase):
    def test_the_preflight_refuses_a_readings_file(self):
        """A file that claims the lock is not a measurement: no such option."""
        with tempfile.TemporaryDirectory(prefix="s4-pre-") as tmp:
            folder = Path(tmp)
            lock = folder / "versions.lock.json"
            lock.write_text(json.dumps(IMPOSSIBLE), encoding="utf-8")
            seen = folder / "observed.json"
            seen.write_text(json.dumps(CLAIMED), encoding="utf-8")
            done = run([str(PREFLIGHT), "--lock", str(lock),
                        "--observed", str(seen), "--json"], cwd=folder)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("--observed", done.stderr)

    def test_the_gate_refuses_a_readings_file(self):
        with tempfile.TemporaryDirectory(prefix="s4-gate-") as tmp:
            folder = Path(tmp)
            seen = folder / "observed.json"
            seen.write_text(json.dumps(CLAIMED), encoding="utf-8")
            config = folder / "launch.json"
            config.write_text(json.dumps({
                "schema": "bvh.launch/1", "credentials": {}, "surfaces": {}}),
                encoding="utf-8")
            done = run([str(LAUNCH_GATE), "--config", str(config),
                        "--observed", str(seen), "--json"], cwd=folder)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("--observed", done.stderr)

    def test_the_lease_start_refuses_a_readings_file(self):
        with tempfile.TemporaryDirectory(prefix="s4-lease-") as tmp:
            folder = Path(tmp)
            seen = folder / "observed.json"
            seen.write_text(json.dumps(CLAIMED), encoding="utf-8")
            done = run([str(RUN_LEASE), "start", "--kind", "suite",
                        "--owner", "lane-a", "--ttl-seconds", "60",
                        "--db", str(folder / "control.db"),
                        "--tree", str(folder), "--observed", str(seen),
                        "--json", "--", sys.executable, "-c", "pass"],
                       cwd=folder)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("--observed", done.stderr)


class TheCommandMeasures(unittest.TestCase):
    def test_the_preflight_reads_a_machine_the_lock_matches(self):
        """The ship's observer reads the planted machine; the lock names it."""
        with tempfile.TemporaryDirectory(prefix="s4-plant-") as tmp:
            folder = Path(tmp)
            root = folder / "machine"
            env = preflight_channel.plant(root)
            lock = preflight_channel.lock(folder / "versions.lock.json", env)
            done = run([str(PREFLIGHT), "--lock", str(lock), "--json"],
                       cwd=root, env=preflight_channel.environ(env))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["code"], None)

    def test_a_component_the_machine_does_not_meet_is_named(self):
        with tempfile.TemporaryDirectory(prefix="s4-bad-") as tmp:
            folder = Path(tmp)
            root = folder / "machine"
            env = preflight_channel.plant(root)
            lock = preflight_channel.lock(folder / "versions.lock.json", env)
            body = json.loads(Path(lock).read_text(encoding="utf-8"))
            body["components"]["gitleaks"]["version"] = "99.99.99"
            Path(lock).write_text(json.dumps(body), encoding="utf-8")
            done = run([str(PREFLIGHT), "--lock", str(lock), "--json"],
                       cwd=root, env=preflight_channel.environ(env))
        self.assertEqual(done.returncode, 4, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], "preflight_refused")
        self.assertRegex(" ".join(report["problems"]), r"gitleaks: locked")


if __name__ == "__main__":
    unittest.main()
