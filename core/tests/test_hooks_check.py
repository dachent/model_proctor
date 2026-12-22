#!/usr/bin/env python3
"""core/hooks_check.py: an unset hooksPath is refused (CTL-4, 5 #31).

Each case is a real temporary git repository (git initialises it in the test, so
the check reads git's own answer). The hook itself is a fixture: the plan's real
pre-push hook is the S7a installer's, and what is proved here is that the check
distinguishes "no hook" from "a hook that refuses nothing".
"""
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "hooks_check.py"

HOOK_REFUSES = '''#!/bin/sh
in=$(cat)
case "$in" in *SEEDED*) echo "refused: seeded"; exit 1;; esac
exit 0
'''
HOOK_ALLOWS = "#!/bin/sh\nexit 0\n"
HOOK_REFUSES_ALL = "#!/bin/sh\nexit 1\n"


def load():
    spec = importlib.util.spec_from_file_location("_hooks_check_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipUnless(shutil.which("git"), "git is required")
class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl4-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True,
                       capture_output=True, text=True, timeout=120)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_hooks_path(self, value):
        subprocess.run(["git", "-C", str(self.repo), "config", "core.hooksPath",
                        value], check=True, capture_output=True, text=True,
                       timeout=120)

    def write_hook(self, name, text, directory=None):
        target = self.repo / (directory or ".git/hooks")
        target.mkdir(parents=True, exist_ok=True)
        path = target / name
        path.write_text(text, encoding="utf-8")
        return path

    def probe_files(self, seeded="SEEDED token here\n", clean="nothing to see\n"):
        bad = self.tmp / "seeded.txt"
        bad.write_text(seeded, encoding="utf-8")
        good = self.tmp / "clean.txt"
        good.write_text(clean, encoding="utf-8")
        return bad, good

    def cli(self, *args):
        return subprocess.run([sys.executable, str(MODULE), *args],
                              capture_output=True, text=True, timeout=120)


class Config(Base):
    def test_an_unset_hooks_path_is_refused(self):
        report = self.mod.check(str(self.repo))
        self.assertFalse(report.ok)
        self.assertEqual(report.code, "hooks_path_unset")

    def test_a_configured_hooks_path_is_read(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", HOOK_REFUSES)
        report = self.mod.check(str(self.repo))
        self.assertTrue(report.ok, report.as_dict())
        self.assertEqual(report.hooks_path, ".git/hooks")

    def test_a_corrupt_config_is_unreadable_not_unset(self):
        (self.repo / ".git" / "config").write_text("garbage [core\n", encoding="utf-8")
        report = self.mod.check(str(self.repo))
        self.assertEqual(report.code, "config_unreadable")

    def test_a_directory_that_is_not_a_repository_is_refused(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        report = self.mod.check(str(plain))
        self.assertEqual(report.code, "repo_not_a_repository")


class Hook(Base):
    def test_a_missing_hook_is_refused(self):
        self.set_hooks_path(".git/hooks")
        report = self.mod.check(str(self.repo))
        self.assertEqual(report.code, "hook_missing")

    def test_an_empty_hook_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-push", "")
        report = self.mod.check(str(self.repo))
        self.assertEqual(report.code, "hook_empty")

    def test_a_missing_hooks_directory_is_refused(self):
        self.set_hooks_path("hooks/absent")
        report = self.mod.check(str(self.repo))
        self.assertEqual(report.code, "hooks_dir_missing")

    def test_a_hooks_path_that_is_a_file_is_refused(self):
        (self.repo / "hooks-file").write_text("x", encoding="utf-8")
        self.set_hooks_path("hooks-file")
        report = self.mod.check(str(self.repo))
        self.assertEqual(report.code, "hooks_dir_not_a_dir")

    def test_a_relative_hooks_path_resolves_against_the_repository(self):
        self.set_hooks_path("tools/hooks")
        self.write_hook("pre-push", HOOK_REFUSES, directory="tools/hooks")
        report = self.mod.check(str(self.repo))
        self.assertTrue(report.ok, report.as_dict())
        self.assertTrue(Path(report.hooks_dir).samefile(self.repo / "tools" / "hooks"))


class Probe(Base):
    def test_a_hook_that_refuses_the_seeded_file_passes(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-commit", HOOK_REFUSES)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-commit", str(bad), str(good))
        self.assertTrue(report.ok, report.as_dict())

    def test_a_hook_that_accepts_the_seeded_file_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-commit", HOOK_ALLOWS)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-commit", str(bad), str(good))
        self.assertFalse(report.ok)
        self.assertEqual(report.code, "hook_did_not_refuse")

    def test_a_hook_that_refuses_everything_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-commit", HOOK_REFUSES_ALL)
        bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-commit", str(bad), str(good))
        self.assertFalse(report.ok)
        self.assertEqual(report.code, "hook_refused_clean")

    def test_a_probe_file_that_is_missing_is_refused(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-commit", HOOK_REFUSES)
        _bad, good = self.probe_files()
        report = self.mod.probe(str(self.repo), "pre-commit",
                                str(self.tmp / "absent.txt"), str(good))
        self.assertEqual(report.code, "probe_missing_file")


class Cli(Base):
    def test_the_cli_exits_one_with_the_code(self):
        run = self.cli("--repo", str(self.repo))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"], "hooks_path_unset")

    def test_the_cli_probes_a_hook(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-commit", HOOK_REFUSES)
        bad, good = self.probe_files()
        run = self.cli("--repo", str(self.repo), "--hook", "pre-commit",
                       "--probe-seeded", str(bad), "--probe-clean", str(good))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_the_cli_exits_one_when_the_hook_refuses_nothing(self):
        self.set_hooks_path(".git/hooks")
        self.write_hook("pre-commit", HOOK_ALLOWS)
        bad, good = self.probe_files()
        run = self.cli("--repo", str(self.repo), "--hook", "pre-commit",
                       "--probe-seeded", str(bad), "--probe-clean", str(good))
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "hook_did_not_refuse")


if __name__ == "__main__":
    unittest.main()
