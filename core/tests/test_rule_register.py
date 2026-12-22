#!/usr/bin/env python3
"""core/rule_register.py: one ranked register, located in the root AGENTS.md.

CTL-7 (5 #5): "a rule outside the root AGENTS.md -> CI red; a shipped default
that contradicts a keyed register rule -> CI red". The fixture root carries a
root rule file, a register whose quotes are in it, and a shipped workflow file
the keyed rules read.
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
MODULE = ROOT / "core" / "rule_register.py"

AGENTS = """# model_proctor

## Commands

CI runs every suite on the Windows runner. Never run `scripts/install.py`
against the real machine.

## Conventions

- **Agent rules live only in this root `AGENTS.md` (CTL-8).**
- Python 3.10, standard library only for control-plane logic.

## Hard rules (from evidence)

- Do not weaken a test, gate or CI check to get green; a lower test count or a
  new skip fails CI by design.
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
      - name: Baseline floor
        run: python scripts/check_baseline.py --baseline docs/baseline/baseline.json
"""

DEFAULTS_MODULE = "FLOOR = 50\n"


def load():
    spec = importlib.util.spec_from_file_location("_rule_register_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rule(**over):
    base = {
        "id": "agent-rules-single-file",
        "rank": 1,
        "cites": "CTL-8",
        "locator": {"heading": "Conventions",
                    "quote": "Agent rules live only in this root `AGENTS.md`"},
        "text": "harness agent rules live only in the repository-root AGENTS.md",
        "config_key": None,
        "required_value": None,
        "default_source": None,
    }
    base.update(over)
    return base


def keyed(**over):
    base = rule(
        id="python-version", rank=2, cites=None,
        locator={"heading": "Conventions",
                 "quote": "Python 3.10, standard library only"},
        text="the control plane runs on Python 3.10",
        config_key="ci.python_version", required_value="3.10",
        default_source={"file": ".github/workflows/ci.yml",
                        "pattern": 'python-version: "([0-9.]+)"',
                        "expect": "3.10"})
    base.update(over)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl7-"))
        (self.tmp / ".github" / "workflows").mkdir(parents=True)
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        (self.tmp / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
        (self.tmp / ".github" / "workflows" / "ci.yml").write_text(CI_YML,
                                                                   encoding="utf-8")
        self.rules = [rule(), keyed()]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rules=None):
        (self.tmp / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps({"schema": "bvh.rules/1",
                        "rules": self.rules if rules is None else rules}, indent=2),
            encoding="utf-8")

    def check(self):
        self.write()
        return self.mod.check(root=self.tmp)


class Locator(Base):
    def test_the_clean_register_is_green(self):
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["rules"], 2)
        self.assertEqual(report["ranks"], [1, 2])

    def test_a_rule_whose_quote_is_missing_is_outside_the_root_file(self):
        self.rules = [rule(locator={"heading": "Conventions",
                                    "quote": "a rule nobody wrote in the root file"})]
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "rule_outside_agents_md")

    def test_a_rule_under_a_missing_heading_is_outside(self):
        self.rules = [rule(locator={"heading": "Rules that do not exist",
                                    "quote": "Agent rules live only in this root"})]
        report = self.check()
        self.assertEqual(report["code"], "rule_outside_agents_md")

    def test_a_rule_citing_an_id_the_root_file_never_names_is_outside(self):
        self.rules = [rule(cites="GOV-9")]
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "rule_id_outside_agents_md")
        self.assertIn("GOV-9", report["detail"])

    def test_the_citations_are_read_from_the_root_file(self):
        report = self.check()
        self.assertIn("CTL-8", report["citations"])


class KeyedDefault(Base):
    def test_a_default_that_contradicts_the_key_is_refused(self):
        (self.tmp / ".github" / "workflows" / "ci.yml").write_text(
            CI_YML.replace('python-version: "3.10"', 'python-version: "3.11"'),
            encoding="utf-8")
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "default_contradicts_rule")
        self.assertIn("3.11", report["detail"])

    def test_the_matching_default_is_green(self):
        self.assertTrue(self.check()["ok"])

    def test_a_missing_source_file_is_refused(self):
        (self.tmp / ".github" / "workflows" / "ci.yml").unlink()
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertIn(report["code"], ("input_missing", "inputs_incomplete"))

    def test_a_pattern_that_is_no_longer_present_is_refused(self):
        (self.tmp / ".github" / "workflows" / "ci.yml").write_text(
            CI_YML.replace("python-version", "target-version"), encoding="utf-8")
        report = self.check()
        self.assertEqual(report["code"], "default_source_pattern_missing")

    def test_a_module_attribute_contradiction_is_refused(self):
        (self.tmp / "core").mkdir()
        (self.tmp / "core" / "defaults.py").write_text(DEFAULTS_MODULE,
                                                        encoding="utf-8")
        self.rules = [rule(id="disk-floor", rank=1, cites=None,
                           config_key="quota.floor",
                           default_source={"module": "core/defaults.py",
                                           "attr": "FLOOR", "expect": 60})]
        report = self.check()
        self.assertEqual(report["code"], "default_contradicts_rule")

    def test_an_unreadable_module_is_refused_not_ignored(self):
        (self.tmp / "core").mkdir()
        (self.tmp / "core" / "defaults.py").write_text("raise SystemExit(2)\n",
                                                        encoding="utf-8")
        self.rules = [rule(id="disk-floor", rank=1, cites=None,
                           config_key="quota.floor",
                           default_source={"module": "core/defaults.py",
                                           "attr": "FLOOR", "expect": 60})]
        report = self.check()
        self.assertEqual(report["code"], "default_source_unreadable")


class Shape(Base):
    def test_duplicate_ranks_are_refused(self):
        self.rules = [rule(), keyed(id="other-rule", rank=1)]
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "rule_register_shape")
        self.assertIn("rule_rank_duplicate", [row["code"] for row in report["problems"]])

    def test_a_rule_without_its_text_is_refused(self):
        broken = rule()
        del broken["text"]
        self.rules = [broken]
        report = self.check()
        self.assertEqual(report["problems"][0]["code"], "rule_register_shape")

    def test_an_empty_register_is_refused_with_counts(self):
        (self.tmp / "docs" / "controls" / "rule-register.json").write_text(
            "", encoding="utf-8")
        with self.assertRaises(self.mod.gate_base.InputRefused) as ctx:
            self.mod.load(self.tmp)
        self.assertEqual(ctx.exception.counts["failed"], 1)

    def test_a_wrong_schema_is_refused(self):
        (self.tmp / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps({"schema": "something/2", "rules": [rule()]}), encoding="utf-8")
        with self.assertRaises(self.mod.RuleRefused) as ctx:
            self.mod.load(self.tmp)
        self.assertEqual(ctx.exception.code, "rule_register_shape")


class Cli(Base):
    def test_the_cli_exits_one_on_a_rule_outside_the_root_file(self):
        self.rules = [rule(cites="GOV-9")]
        self.write()
        run = subprocess.run([sys.executable, str(MODULE), "--check",
                              "--root", str(self.tmp)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"],
                         "rule_id_outside_agents_md")


class RealRegister(unittest.TestCase):
    def test_this_repository_register_is_green(self):
        mod = load()
        report = mod.check(root=ROOT)
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertGreaterEqual(report["rules"], 6)
        self.assertGreaterEqual(report["keyed"], 3)


if __name__ == "__main__":
    unittest.main()
