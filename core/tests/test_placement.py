#!/usr/bin/env python3
"""core/placement.py: an added CLAUDE.md or a rule outside the root turns CI red.

CTL-8 (5 #5; AG, SoT D9). Leg 1 is the S1a half, registered here: the
`AGENTS.md`/`CLAUDE.md` scan is `core/paths.py`'s, and this module adds the other
instruction file names a host reads. Leg 2 is the rule definition: a rule may be
defined in the root `AGENTS.md` and nowhere else. Leg 3 is the register's own
answer (`core/rule_register.py`), which the last case runs on this repository.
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
MODULE = ROOT / "core" / "placement.py"

AGENTS = """# model_proctor

## Commands

CI runs every suite on the Windows runner.

## Conventions

- **Agent rules live only in this root `AGENTS.md` (CTL-8).**
- Python 3.10, standard library only for control-plane logic.
"""

CI_YML = """name: CI

on:
  push:
    branches: [main]

jobs:
  suites:
    runs-on: windows-latest
    steps:
      - uses: actions/setup-python@v5
        with:
          python-version: "3.10"
"""


def load():
    spec = importlib.util.spec_from_file_location("_placement_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def register_document():
    return {"schema": "bvh.rules/1", "rules": [{
        "id": "agent-rules-single-file", "rank": 1, "cites": "CTL-8",
        "locator": {"heading": "Conventions",
                    "quote": "Agent rules live only in this root `AGENTS.md`"},
        "text": "harness agent rules live only in the repository-root AGENTS.md",
        "config_key": None, "required_value": None, "default_source": None}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl8-"))
        (self.tmp / ".github" / "workflows").mkdir(parents=True)
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        (self.tmp / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
        (self.tmp / ".github" / "workflows" / "ci.yml").write_text(CI_YML,
                                                                   encoding="utf-8")
        (self.tmp / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps(register_document(), indent=2), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def check(self):
        return self.mod.check(root=self.tmp)


class AgentFiles(Base):
    def test_the_clean_tree_is_green(self):
        report = self.check()
        self.assertTrue(report["ok"], report)

    def test_an_added_claude_md_turns_the_check_red(self):
        (self.tmp / "pkg").mkdir()
        (self.tmp / "pkg" / "CLAUDE.md").write_text("# rules\n", encoding="utf-8")
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "agent_rule_file_outside")
        self.assertEqual(report["offenders"][0]["file"], "pkg/CLAUDE.md")

    def test_an_added_nested_agents_md_turns_it_red(self):
        (self.tmp / "pkg").mkdir()
        (self.tmp / "pkg" / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
        report = self.check()
        self.assertEqual(report["code"], "agent_rule_file_outside")

    def test_an_added_cursorrules_turns_it_red(self):
        (self.tmp / ".cursorrules").write_text("do as I say\n", encoding="utf-8")
        report = self.check()
        self.assertEqual(report["code"], "agent_rule_file_outside")

    def test_a_global_style_copilot_file_turns_it_red(self):
        (self.tmp / ".github" / "copilot-instructions.md").write_text(
            "rules\n", encoding="utf-8")
        report = self.check()
        self.assertEqual(report["code"], "agent_rule_file_outside")

    def test_a_missing_root_agents_md_is_refused(self):
        (self.tmp / "AGENTS.md").unlink()
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertIn(report["code"], ("input_missing", "inputs_incomplete"))


class RuleDefinitions(Base):
    def test_a_rule_defined_in_another_file_turns_it_red(self):
        (self.tmp / "docs" / "notes.md").write_text(
            "# notes\n\n[CTL-8] agent rules live wherever I say\n", encoding="utf-8")
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "rule_defined_outside_agents_md")
        self.assertEqual(report["offenders"][0]["rule"], "CTL-8")

    def test_a_rule_defined_in_the_root_agents_md_is_allowed(self):
        (self.tmp / "AGENTS.md").write_text(
            AGENTS + "\n## Rules\n\n[CTL-8] agent rules live only here\n",
            encoding="utf-8")
        report = self.check()
        self.assertTrue(report["ok"], report)

    def test_prose_citation_is_not_a_definition(self):
        (self.tmp / "docs" / "notes.md").write_text(
            "# notes\n\nSee CTL-8 and STO-1 for the rule.\n", encoding="utf-8")
        self.assertTrue(self.check()["ok"])

    def test_a_rule_named_by_a_slug_line_is_a_definition(self):
        (self.tmp / "docs" / "notes.md").write_text(
            "RULE-notes-1: agents do as they are told\n", encoding="utf-8")
        report = self.check()
        self.assertEqual(report["code"], "rule_defined_outside_agents_md")


class Register(Base):
    def test_a_register_rule_outside_the_root_file_turns_it_red(self):
        document = register_document()
        document["rules"][0]["cites"] = "GOV-9"
        (self.tmp / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps(document), encoding="utf-8")
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "rule_id_outside_agents_md")


class Cli(Base):
    def test_the_cli_exits_one_on_an_added_claude_md(self):
        (self.tmp / "pkg").mkdir()
        (self.tmp / "pkg" / "CLAUDE.md").write_text("# rules\n", encoding="utf-8")
        run = subprocess.run([sys.executable, str(MODULE), "--check",
                              "--root", str(self.tmp)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        document = json.loads(run.stdout)
        self.assertEqual(document["code"], "agent_rule_file_outside")
        self.assertEqual(document["counts"]["offenders"], 1)


class RealTree(unittest.TestCase):
    def test_this_repository_places_every_rule_in_the_root_agents_md(self):
        mod = load()
        report = mod.check(root=ROOT)
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertEqual(report["counts"]["offenders"], 0)


if __name__ == "__main__":
    unittest.main()
