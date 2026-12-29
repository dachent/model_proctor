#!/usr/bin/env python3
"""RUN-5#1: an install cut from the integration branch, and the record it leaves.

One real run of the shipped installer, into a temporary governor root, from the
integration branch's head: the manifest, the authorized revision and the install
record must state the **sha** the release was cut from, and one tick of the
installed release must run. Nothing of this machine is touched: the governor's
root lives under a temporary `BVH_ROOT`, the runtime is a stub, and the `fake`
family needs no host.

The branch NAME is not in any record today (the installer names the repository
and the sha); that is written in the lane's report, not asserted here as if the
product did it.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_run5_install.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gov_kit  # noqa: E402

BRANCH = "origin/integration/s3"


def branch_sha(repo=None):
    repo = repo or _REPO
    done = subprocess.run(["git", "-C", str(repo), "rev-parse", BRANCH],
                          capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise unittest.SkipTest("this clone has no %s: %s"
                                % (BRANCH, done.stderr.strip()[-200:]))
    return done.stdout.strip()


class IntegrationInstall(unittest.TestCase):
    """The installer from the integration head, its record, and one tick."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run5-install-"))
        self.addCleanup(self._tidy)
        self.harness = self.tmp / "harness"
        self.root = self.harness / "gov"
        self.root.mkdir(parents=True)
        for name in ("wt", "cache", "sessions"):
            (self.harness / name).mkdir(parents=True, exist_ok=True)

    def _tidy(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def env(self):
        env = dict(os.environ)
        env.pop("PYTHONPYCACHEPREFIX", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["BVH_ROOT"] = str(self.harness)
        return env

    def install(self):
        runtime = self.tmp / "runtime"
        runtime.mkdir(exist_ok=True)
        (runtime / "python.exe").write_bytes(b"MZ")
        done = subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO / "scripts" / "install.py"),
             "--governor-release", BRANCH, "--gov-root", str(self.root),
             "--repo-root", str(_REPO), "--no-first-tick", "--family", "fake",
             "--runtime", str(runtime)],
            capture_output=True, text=True, encoding="utf-8", timeout=420,
            cwd=str(_REPO), env=self.env())
        return done

    def test_the_record_states_the_sha_the_release_was_cut_from(self):
        sha = branch_sha()
        done = self.install()
        self.assertEqual(done.returncode, 0, (done.stdout[-900:],
                                              done.stderr[-900:]))
        record = json.loads(done.stdout)
        self.assertEqual(record.get("state"), "installed", record.get("state"))
        self.assertEqual(record.get("revision"), sha)
        folder = Path(record.get("folder") or "")
        manifest = json.loads((folder / "release-manifest.json").read_text(
            encoding="utf-8"))
        self.assertEqual(manifest.get("revision"), sha)
        self.assertTrue(str(manifest.get("source") or "").endswith("@" + sha),
                        manifest.get("source"))
        authorized = json.loads((self.root / "authorized.json").read_text(
            encoding="utf-8"))
        self.assertEqual(authorized.get("revision"), sha)
        # and the installed release starts and ticks once, as its own process
        config = self.root / "config.json"
        self.assertTrue(config.is_file(), "the installer wrote no config")
        tick = subprocess.run(
            gov_kit.governor_start(_REPO / "packages" / "arguspilot" / "gov"
                                   / "tick.py", ["--config", config, "--once"]),
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            cwd=str(folder), env=self.env())
        report = None
        for stream in (tick.stdout, tick.stderr):
            try:
                report = json.loads(stream)
                break
            except ValueError:
                continue
        self.assertIsNotNone(report, (tick.stdout[-600:], tick.stderr[-600:]))
        self.assertEqual(report.get("adapters", {}).get("family"), "fake", report)
