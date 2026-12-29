#!/usr/bin/env python3
"""RUN-5#1: an install cut from a branch, and the record it leaves.

One real run of the shipped installer, into a temporary governor root, from a
branch this test makes **in a temporary clone of the tree under test** — so the
revision is this code, at this head, and the clone's refs are the test's own.
Nothing of this machine is touched: the governor's root lives under a temporary
`BVH_ROOT`, the runtime is a stub, and the `fake` family needs no host.

The record keeps the NAME the installer was given beside the sha (r41): the sha
is the one authority, the name is for a reader.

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

BRANCH = "integration/probe"
FAMILY = "fake"


def git(args, cwd):
    return subprocess.run(["git", "-c", "commit.gpgsign=false"] + list(args),
                          cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", timeout=300)


class IntegrationInstall(unittest.TestCase):
    """The installer from a branch of a temporary clone, its record, one tick."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run5-install-"))
        self.addCleanup(self._tidy)
        self.harness = self.tmp / "harness"
        self.root = self.harness / "gov"
        self.root.mkdir(parents=True)
        for name in ("wt", "cache", "sessions"):
            (self.harness / name).mkdir(parents=True, exist_ok=True)
        # the code under test, at this head, in a clone of the test's own: its
        # refs are the test's, and nothing is written into the tree it tests
        self.clone = self.tmp / "clone"
        done = git(["clone", "--quiet", "--shared", "--no-checkout",
                    str(_REPO), str(self.clone)], self.tmp)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        head = git(["rev-parse", "HEAD"], _REPO)
        self.assertEqual(head.returncode, 0, head.stderr[-600:])
        self.sha = head.stdout.strip()
        for args in (("checkout", "--quiet", self.sha),
                     ("branch", BRANCH, self.sha)):
            run = git(args, self.clone)
            self.assertEqual(run.returncode, 0, run.stderr[-600:])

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
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO / "scripts" / "install.py"),
             "--governor-release", BRANCH, "--gov-root", str(self.root),
             "--repo-root", str(self.clone), "--no-first-tick",
             "--family", FAMILY, "--runtime", str(runtime)],
            capture_output=True, text=True, encoding="utf-8", timeout=420,
            cwd=str(_REPO), env=self.env())

    def test_the_record_states_the_name_and_the_sha_it_was_cut_from(self):
        done = self.install()
        self.assertEqual(done.returncode, 0, (done.stdout[-900:],
                                              done.stderr[-900:]))
        record = json.loads(done.stdout)
        self.assertEqual(record.get("state"), "installed", record.get("state"))
        self.assertEqual(record.get("revision"), self.sha)
        self.assertEqual(record.get("revision_name"), BRANCH)
        folder = Path(record.get("folder") or "")
        manifest = json.loads((folder / "release-manifest.json").read_text(
            encoding="utf-8"))
        self.assertEqual(manifest.get("revision"), self.sha)
        self.assertEqual(manifest.get("revision_name"), BRANCH)
        self.assertTrue(str(manifest.get("source") or "").endswith("@" + self.sha),
                        manifest.get("source"))
        authorized = json.loads((self.root / "authorized.json").read_text(
            encoding="utf-8"))
        self.assertEqual(authorized.get("revision"), self.sha)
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
        self.assertEqual(report.get("adapters", {}).get("family"), FAMILY, report)
