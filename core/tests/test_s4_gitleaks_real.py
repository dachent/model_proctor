#!/usr/bin/env python3
"""AF-1: the real pinned gitleaks answers `--version`, and the observer reads it.

The real program answers `version` with its bare number and `--version` with
`gitleaks version 8.28.0`; the observer asks the second and still demands the
name. This node runs the real binary where the lock's version and sha256 are
installed, and is skipped by name where it is not.
"""
import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import paths  # noqa: E402
import preflight  # noqa: E402

LOCK = ROOT / "versions.lock.json"


def pinned():
    body = json.loads(LOCK.read_text(encoding="utf-8"))
    return body["components"]["gitleaks"]


def candidate(tools):
    """The same candidates the observer reads, in the same order."""
    root = Path(tools)
    for one in (root / "gitleaks.exe", root / "gitleaks",
                root / "gitleaks.cmd", root / "gitleaks.bat",
                root.parent / "gitleaks" / "gitleaks.exe",
                root.parent / "gitleaks.exe"):
        if one.is_file():
            return one
    return None


class TheRealPinnedGitleaks(unittest.TestCase):
    def setUp(self):
        self.pin = pinned()
        self.tools = paths.get("tools", os.environ)
        self.binary = candidate(self.tools)
        if self.binary is None:
            self.skipTest("the pinned gitleaks %s is not installed under %s"
                          % (self.pin["version"], self.tools))
        digest = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        if digest != self.pin["sha256"]:
            self.skipTest("%s is not the pinned gitleaks %s (sha256 %s...)"
                          % (self.binary, self.pin["version"], digest[:12]))

    def test_the_real_binary_answers_the_two_forms_as_the_lock_says(self):
        bare = subprocess.run([str(self.binary), "version"],
                              capture_output=True, text=True, timeout=120)
        dashed = subprocess.run([str(self.binary), "--version"],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertEqual(bare.stdout.strip(), self.pin["version"],
                         "the real binary's `version` is not the bare number")
        self.assertNotIn("gitleaks", bare.stdout.lower())
        self.assertEqual(dashed.returncode, 0, dashed.stderr)
        self.assertEqual(dashed.stdout.strip(),
                         "gitleaks version " + self.pin["version"],
                         "the real binary's `--version` does not name itself")

    def test_the_observer_reads_the_real_binary(self):
        seen = preflight.observe(
            "gitleaks", environ=dict(os.environ, BVH_PATH_TOOLS=self.tools))
        self.assertNotIn("error", seen, seen)
        self.assertEqual(seen["version"], self.pin["version"], seen)
        self.assertEqual(Path(seen["source"]), self.binary, seen)


if __name__ == "__main__":
    unittest.main()
