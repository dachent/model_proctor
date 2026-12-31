#!/usr/bin/env python3
"""CTL-8#3 at the documented SECOND onboarding command: `scripts/install.py --hooks`.

`docs/ONBOARDING.md` tells an operator of another repository to run two commands;
this is the second: it puts `.githooks/pre-push` and both settings into the named
project and ends with the hook's own check. The clause it must not break is that
the project's **agent files** are left byte for byte as they were — `AGENTS.md`,
`CLAUDE.md` and the rule folder beside them — while the hook really is in force.

The target is an invented project: a real `git init`, its own `AGENTS.md`, a
`CLAUDE.md`, and `.claude/rules/` with two files. The command runs as a child
process from this checkout, the way the document runs it.

Red first: a planted write in the `--hooks` branch of `scripts/install.py`
(`AGENTS.md` overwritten before the hook goes in) makes the byte comparison fail.

Run: python -m unittest discover -s scripts/tests -p "test_o3_hooks_onboarding.py" -v
"""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "scripts" / "install.py"
HOOK = ROOT / ".githooks" / "pre-push"

AGENTS = "# the target's own agent rules\nthe project's words, untouched\n"
CLAUDE = "# the target's own Claude rules\nread the plan before a change\n"
RULES = {"house.md": "# how this project runs\nthe house rules\n",
         "secrets.md": "# what never leaves\nthe secret rules\n"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl8-hooks-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.target = self.tmp / "target"
        self.target.mkdir()
        done = subprocess.run(["git", "init", "--quiet", str(self.target)],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        (self.target / "AGENTS.md").write_text(AGENTS, encoding="utf-8",
                                               newline="")
        (self.target / "CLAUDE.md").write_text(CLAUDE, encoding="utf-8",
                                               newline="")
        rules = self.target / ".claude" / "rules"
        rules.mkdir(parents=True)
        for name, text in RULES.items():
            (rules / name).write_text(text, encoding="utf-8", newline="")

    def surface(self):
        """The agent files' bytes, by relative path: exactly what must not move."""
        paths = [self.target / "AGENTS.md", self.target / "CLAUDE.md"]
        paths += sorted((self.target / ".claude").rglob("*"))
        out = {}
        for one in paths:
            if one.is_file():
                out[one.relative_to(self.target).as_posix()] = hashlib.sha256(
                    one.read_bytes()).hexdigest()
        return out

    def before(self):
        return self.surface()

    def run_hooks(self):
        done = subprocess.run(
            [sys.executable, str(INSTALL), "--hooks", str(self.target),
             "--harness", str(ROOT)], capture_output=True, text=True,
            encoding="utf-8", timeout=300)
        try:
            body = json.loads(done.stdout)
        except ValueError:
            body = {"ok": None, "code": "unreadable", "stdout": done.stdout[-400:],
                    "stderr": done.stderr[-400:]}
        return done.returncode, body

    def setting(self, name):
        done = subprocess.run(["git", "-C", str(self.target), "config", "--get",
                               name], capture_output=True, text=True, timeout=120)
        return (done.stdout or "").strip() if done.returncode == 0 else ""


class Onboarding(Base):
    def test_the_second_command_leaves_the_agent_files_and_installs_the_hook(self):
        before = self.before()
        rc, body = self.run_hooks()
        self.assertEqual(rc, 0, body)
        self.assertTrue(body.get("ok"), body)
        # the hook is really there, and it is the shipped one's bytes
        installed = self.target / ".githooks" / "pre-push"
        self.assertTrue(installed.is_file(), installed)
        self.assertEqual(installed.read_bytes(), HOOK.read_bytes())
        self.assertEqual(self.setting("core.hooksPath"), ".githooks")
        self.assertTrue(self.setting("bvh.harness").strip(), "bvh.harness is set")
        # and the agent files are byte for byte what they were
        self.assertEqual(self.surface(), before,
                         "the onboarding command changed an agent file")


if __name__ == "__main__":
    unittest.main()
