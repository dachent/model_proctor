#!/usr/bin/env python3
"""CTL-8: agent rules live only in the repo-root AGENTS.md.

Two controls, one rule:
  * the write allowlist refuses every global and target agent file, for every
    role, and allows only the repo's own root AGENTS.md (owner/governor);
  * a repository scan names any other AGENTS.md/CLAUDE.md, so a step that adds
    one turns the suite red (CI rule; S4 registers it).
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATHS_PY = ROOT / "core" / "paths.py"


def load_paths():
    spec = importlib.util.spec_from_file_location("_paths_ctl8_under_test", PATHS_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AllowlistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl8-"))
        self.paths = load_paths()
        self._saved = {k: os.environ.get(k) for k in
                       ("BVH_PATH_KIMI_HOME", "BVH_PATH_CLAUDE_HOME", "BVH_PATH_TOOLS")}
        os.environ["BVH_PATH_KIMI_HOME"] = str(self.tmp / "home" / ".kimi-code")
        os.environ["BVH_PATH_CLAUDE_HOME"] = str(self.tmp / "home" / ".claude")
        os.environ["BVH_PATH_TOOLS"] = str(self.tmp / "tools")

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_repo_root_agents_md_is_the_allowed_location(self):
        for role in (self.paths.ROLE_OWNER, self.paths.ROLE_GOVERNOR):
            self.assertEqual(
                self.paths.resolve("write", ROOT / "AGENTS.md", role=role),
                ROOT / "AGENTS.md")

    def test_a_worker_may_not_rewrite_the_rule_file(self):
        with self.assertRaises(self.paths.PathRefused):
            self.paths.resolve("write", ROOT / "AGENTS.md",
                               role=self.paths.ROLE_AGENT)

    def test_allowlist_refuses_global_agent_files(self):
        globals_ = [
            self.paths.roots()["claude_home"] / "CLAUDE.md",
            self.paths.roots()["claude_home"] / "AGENTS.md",
            self.paths.roots()["kimi_home"] / "AGENTS.md",
            self.paths.roots()["kimi_home"] / "CLAUDE.md",
        ]
        for role in (self.paths.ROLE_AGENT, self.paths.ROLE_GOVERNOR,
                     self.paths.ROLE_OWNER):
            for target in globals_:
                with self.subTest(role=role, target=str(target)):
                    with self.assertRaises(self.paths.PathRefused):
                        self.paths.resolve("write", target, role=role)

    def test_target_agent_files_refused(self):
        target = self.tmp / "target-repo" / "CLAUDE.md"
        for role in (self.paths.ROLE_AGENT, self.paths.ROLE_GOVERNOR,
                     self.paths.ROLE_OWNER):
            with self.subTest(role=role):
                with self.assertRaises(self.paths.PathRefused):
                    self.paths.resolve("write", target, role=role)

    def test_a_different_root_agents_md_is_refused(self):
        with self.assertRaises(self.paths.PathRefused):
            self.paths.resolve("write", self.tmp / "pkg" / "AGENTS.md",
                               role=self.paths.ROLE_OWNER)


class RepoScanTest(unittest.TestCase):
    def setUp(self):
        self.paths = load_paths()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl8-scan-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_repo_has_no_foreign_agent_rule_files(self):
        """The CI rule: this very repository must stay clean."""
        self.assertEqual(self.paths.agent_rule_files(ROOT), [])

    def test_nested_claude_md_is_an_offender(self):
        (self.tmp / "AGENTS.md").write_text("# root\n", encoding="utf-8")
        (self.tmp / "pkg").mkdir()
        (self.tmp / "pkg" / "CLAUDE.md").write_text("# rule\n", encoding="utf-8")
        offenders = self.paths.agent_rule_files(self.tmp)
        self.assertEqual([p.relative_to(self.tmp).as_posix() for p in offenders],
                         ["pkg/CLAUDE.md"])

    def test_a_root_level_agents_md_is_not_an_offender(self):
        (self.tmp / "AGENTS.md").write_text("# root\n", encoding="utf-8")
        self.assertEqual(self.paths.agent_rule_files(self.tmp), [])

    def test_nested_venv_is_not_pruned(self):
        """Only the repository root's heavy directories are skipped.

        A rule file one level down is still a rule file; pruning venv/ or
        node_modules/ at any depth would hide it.
        """
        (self.tmp / "pkg" / "venv").mkdir(parents=True)
        (self.tmp / "pkg" / "venv" / "CLAUDE.md").write_text("# rule\n", encoding="utf-8")
        offenders = self.paths.agent_rule_files(self.tmp)
        self.assertEqual([p.relative_to(self.tmp).as_posix() for p in offenders],
                         ["pkg/venv/CLAUDE.md"])

    def test_cli_scan_fails_on_nested_claude_md(self):
        (self.tmp / "pkg").mkdir()
        (self.tmp / "pkg" / "CLAUDE.md").write_text("# rule\n", encoding="utf-8")
        run = subprocess.run([sys.executable, str(PATHS_PY), "--scan-agent-files",
                              str(self.tmp)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("pkg", run.stdout + run.stderr)

    def test_cli_scan_passes_on_a_clean_tree(self):
        (self.tmp / "AGENTS.md").write_text("# root\n", encoding="utf-8")
        run = subprocess.run([sys.executable, str(PATHS_PY), "--scan-agent-files",
                              str(self.tmp)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
