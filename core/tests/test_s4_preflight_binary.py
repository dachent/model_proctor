#!/usr/bin/env python3
"""L-5: the gitleaks reading is a program's answer, not a version-shaped token.

`_observe_gitleaks` matched the first version-shaped token of whatever binary
was named `gitleaks.exe`, ignored its exit status and never asked it to name
itself: a copy of `git.exe` planted as `tools/gitleaks.exe` answered
`git version 2.43.0` and the preflight read `2.43.0` as gitleaks. The observer
now requires the candidate to exit 0 and to name itself `gitleaks`; the
configured folders are still the operator's (nothing outside them is searched).

Run: python -m unittest discover -s core/tests -p "test_s4_preflight_binary.py" -v
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "preflight.py"


def load():
    spec = importlib.util.spec_from_file_location("_preflight_l5", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def machine(folder):
    """A machine whose `tools` root the test fills; a host instance and manifest."""
    folder = Path(folder)
    tools = folder / "tools"
    tools.mkdir(parents=True)
    home = folder / "kimi"
    instances = home / "server" / "instances"
    instances.mkdir(parents=True)
    (instances / "host.json").write_text(
        json.dumps({"host_version": "2.11.0", "heartbeat_at": 1}),
        encoding="utf-8")
    manifest = folder / "plugins" / "managed" / "superpowers"
    manifest.mkdir(parents=True)
    (manifest / "package.json").write_text(json.dumps({"version": "7.0.1"}),
                                          encoding="utf-8")
    return tools, {"BVH_PATH_TOOLS": str(tools),
                   "BVH_PATH_KIMI_HOME": str(home),
                   "BVH_PATH_SKILLS": str(folder / "skills")}


GIT_CANDIDATES = (
    Path("C:/Program Files/Git/mingw64/bin/git.exe"),
    Path("C:/Program Files/Git/bin/git.exe"),
    Path("C:/Program Files/Git/cmd/git.exe"),
    Path("C:/Program Files (x86)/Git/mingw64/bin/git.exe"),
    Path("C:/Program Files (x86)/Git/cmd/git.exe"),
)


def real_git():
    """A real git.exe (not the managed shim), one that answers `version`."""
    for candidate in GIT_CANDIDATES:
        if not candidate.is_file():
            continue
        run = subprocess.run([str(candidate), "version"], capture_output=True,
                             text=True, timeout=60)
        if run.returncode == 0 and "git version" in (run.stdout or ""):
            return candidate
    return None


def answer(binary, *argv):
    """One program's own answer to one question, asked the way the reader asks."""
    return subprocess.run(
        [os.environ.get("COMSPEC") or "cmd.exe", "/c", str(binary)] + list(argv),
        capture_output=True, text=True, timeout=60)


class TheProgramAnswers(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.holder = tempfile.TemporaryDirectory(prefix="preflight-l5-")
        self.addCleanup(self.holder.cleanup)
        self.folder = Path(self.holder.name)

    def observe(self, env):
        return self.mod.observe("gitleaks", environ=dict(os.environ, **env))

    def test_a_binary_that_does_not_name_gitleaks_is_refused(self):
        """The reader's plant: a real program (git) answering `version`."""
        tools, env = machine(self.folder / "not-gitleaks")
        source = real_git()
        self.assertIsNotNone(source, "this machine has no real git to plant")
        shutil.copyfile(source, tools / "gitleaks.exe")
        seen = self.observe(env)
        self.assertIn("error", seen, seen)
        self.assertIn("gitleaks", seen["error"])

    def test_a_binary_that_fails_its_version_is_refused(self):
        tools, env = machine(self.folder / "fails")
        (tools / "gitleaks.cmd").write_text(
            "@echo off\r\n"
            "if \"%~1\"==\"version\" (echo 9.9.9) else "
            "(echo gitleaks version 9.9.9)\r\n"
            "@exit /b 3\r\n",
            encoding="ascii", newline="")
        seen = self.observe(env)
        self.assertIn("error", seen, seen)

    def test_a_gitleaks_that_exits_zero_and_names_itself_is_read(self):
        tools, env = machine(self.folder / "good")
        (tools / "gitleaks.cmd").write_text(
            "@echo off\r\n"
            "if \"%~1\"==\"version\" (echo 9.9.9) else "
            "(echo gitleaks version 9.9.9)\r\n"
            "@exit /b 0\r\n",
            encoding="ascii", newline="")
        # The real program's two answers, on a fake: `version` is the bare
        # number and names no program, `--version` names itself -- which is why
        # the reader asks the second. Both stand here as assertions, so the
        # unit suite still says so where the real binary is not installed.
        bare = answer(tools / "gitleaks.cmd", "version")
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertEqual(bare.stdout.strip(), "9.9.9",
                         "the program's `version` is not the bare number")
        self.assertNotIn("gitleaks", bare.stdout.lower())
        named = answer(tools / "gitleaks.cmd", "--version")
        self.assertEqual(named.returncode, 0, named.stderr)
        self.assertEqual(named.stdout.strip(), "gitleaks version 9.9.9")
        seen = self.observe(env)
        self.assertNotIn("error", seen, seen)
        self.assertEqual(seen["version"], "9.9.9", seen)


if __name__ == "__main__":
    unittest.main()
