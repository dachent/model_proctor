#!/usr/bin/env python3
"""core/placement.py: only the root AGENTS.md may hold an agent rule.

CTL-8 (5 #5; AG, SoT D9). Round 2 adds the instruction-file names and folders a
host reads, the rule-definition forms, the wrapped-citation and code-sample
exemptions, the reviewed record directories, and a junction that is reported and
never followed.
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
MODULE = ROOT / "core" / "placement.py"

AGENTS = '''# model_proctor

## Commands

- `core/paths.py` — the one write-path source (STO-1).
- CI: GitHub Actions runs every suite on `windows-latest` on push/PR to main
  (the control plane is Windows-native; green on ubuntu would lie).

## Conventions

- **Agent rules live only in this root `AGENTS.md` (CTL-8).**
- Python 3.10, standard library only for control-plane logic.

## Ported rules (argus-pilot, S-IMP)

- Every test directory is listed in `.github/workflows/ci.yml`, and
  `docs/baseline/baseline.json` carries the floor.
'''

PATHS = 'AGENT_RULE_NAMES = ("AGENTS.MD", "CLAUDE.MD")\n'
SUITES = ["packages/arguspilot/tests", "harnesses/kimi-code/delegate/tests",
          "harnesses/kimi-code/runner/tests", "harnesses/kimi-code/replay/tests",
          "harnesses/kimi-code/wirewatch/tests", "harnesses/kimi-code/loop/tests",
          "core/tests", "scripts/tests", "evals/tests"]
REGISTRY = json.dumps({"schema": "bvh.controls/1", "controls": [
    {"id": "ctl-x-one", "requirement": "CTL-1", "owner_step": "S4",
     "module": "tool.py", "state": "live",
     "entry_point": ["python", "{repo}/tool.py"],
     "seed": {"files": {"d": "BAD"}, "args": ["{tree}/d"], "expect_exit": 1,
              "expect_code": "refused"},
     "twin": {"files": {"d": "GOOD"}, "args": ["{tree}/d"], "expect_exit": 0},
     "acceptance_test": "core/tests/test_stub.py::Stub::test_ok"}]}, indent=2)


def load():
    spec = importlib.util.spec_from_file_location("_placement_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RULES = [{"id": "agent-rules-single-file", "rank": 1, "cites": "CTL-8",
          "locator": {"heading": "Conventions",
                      "quote": "Agent rules live only in this root `AGENTS.md`"},
          "text": "Agent rules live only in this root `AGENTS.md` (CTL-8).",
          "config_key": None, "required_value": None, "default_source": None}]


def ci_text():
    suites = "\n".join('            "%s",' % s for s in SUITES)
    return ("name: CI\n\non:\n  push:\n    branches: [main]\n\njobs:\n  suites:\n"
            "    runs-on: windows-latest\n    steps:\n"
            "      - uses: actions/setup-python@v5\n        with:\n"
            '          python-version: "3.10"\n'
            "      - name: Suite matrix\n        shell: pwsh\n        run: |\n"
            "          $suites = @(\n" + suites + "\n          )\n"
            "      - name: Controls\n        shell: pwsh\n        run: |\n"
            "          python core/control_registry.py --check\n"
            "          python core/rule_register.py --check\n"
            "          python core/placement.py --check\n"
            "      - name: Seed runner\n        shell: pwsh\n        run: |\n"
            "          python core/seed_runner.py --all\n"
            "      - name: Baseline\n        shell: pwsh\n        run: |\n"
            "          python scripts/check_baseline.py --baseline "
            "docs/baseline/baseline.json --current current-counts.json\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl8-"))
        (self.tmp / "AGENTS.md").write_text(AGENTS, encoding="utf-8", newline="")
        (self.tmp / "core").mkdir()
        (self.tmp / "core" / "paths.py").write_text(PATHS, encoding="utf-8",
                                                    newline="")
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        (self.tmp / "docs" / "controls" / "registry.json").write_text(
            REGISTRY, encoding="utf-8", newline="")
        (self.tmp / ".github" / "workflows").mkdir(parents=True)
        (self.tmp / ".github" / "workflows" / "ci.yml").write_text(
            ci_text(), encoding="utf-8", newline="")
        self.set_register()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_register(self, rules=None, records=()):
        (self.tmp / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps({"schema": "bvh.rules/1", "rules": rules or RULES,
                        "rule_ids": ["CTL-8", "STO-1"],
                        "control_ids": ["ctl-x-one"],
                        "records": list(records)}, indent=2),
            encoding="utf-8", newline="")

    def add(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")

    def check(self):
        return self.mod.check(root=self.tmp)


class AgentFiles(Base):
    def test_the_clean_tree_is_green(self):
        report = self.check()
        self.assertTrue(report["ok"], report)

    def test_an_added_claude_md_turns_the_check_red(self):
        self.add("pkg/CLAUDE.md", "# rules\n")
        report = self.check()
        self.assertEqual(report["code"], "agent_rule_file_outside")
        self.assertEqual(report["offenders"][0]["file"], "pkg/CLAUDE.md")

    def test_a_lower_case_name_is_found(self):
        self.add("pkg/claude.md", "# rules\n")
        self.assertEqual(self.check()["code"], "agent_rule_file_outside")

    def test_an_added_cursorrules_turns_it_red(self):
        self.add(".cursorrules", "do as I say\n")
        self.assertEqual(self.check()["code"], "agent_rule_file_outside")

    def test_a_rule_folder_is_refused(self):
        for name in (".cursor/rules/x.mdc", ".windsurf/rules/x.md",
                     ".claude/rules/x.md", ".github/instructions/x.md",
                     ".clinerules/x.md"):
            with self.subTest(name=name):
                self.add(name, "always do x\n")
                self.assertEqual(self.check()["code"], "agent_rule_file_outside")
                (self.tmp / name).unlink()

    def test_the_other_instruction_names_are_refused(self):
        for name in ("AGENTS.override.md", "GEMINI.md", "QWEN.md", "KIMI.md",
                     "CONVENTIONS.md", "CLAUDE.txt", ".rules",
                     "pkg/.windsurfrules", "pkg/copilot-instructions.md"):
            with self.subTest(name=name):
                self.add(name, "rules\n")
                self.assertEqual(self.check()["code"], "agent_rule_file_outside")
                (self.tmp / name).unlink()

    def test_a_rule_file_under_venv_or_node_modules_is_still_found(self):
        for name in ("venv/CLAUDE.md", "pkg/node_modules/CLAUDE.md",
                     "node_modules/x/GEMINI.md"):
            with self.subTest(name=name):
                self.add(name, "rules\n")
                self.assertEqual(self.check()["code"], "agent_rule_file_outside")
                (self.tmp / name).unlink()

    def test_a_skill_file_is_not_a_standing_rule(self):
        self.add(".claude/skills/x/SKILL.md", "# skill\n")
        self.assertTrue(self.check()["ok"], self.check())

    def test_a_missing_root_agents_md_is_refused(self):
        (self.tmp / "AGENTS.md").unlink()
        self.assertIn(self.check()["code"], ("input_missing", "inputs_incomplete"))

    @unittest.skipUnless(os.name == "nt", "junctions are Windows-only")
    def test_a_junction_is_reported_and_not_followed(self):
        outside = Path(tempfile.mkdtemp(prefix="ctl8-out-"))
        (outside / "CLAUDE.md").write_text("rules\n", encoding="utf-8")
        link = self.tmp / "docs" / "jn"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                              capture_output=True, text=True)
        try:
            if made.returncode != 0:
                self.skipTest("cannot create a junction here")
            report = self.check()
            self.assertFalse(report["ok"])
            self.assertEqual(report["code"], "agent_rule_file_unreadable")
        finally:
            if made.returncode == 0:
                os.rmdir(link)
            shutil.rmtree(outside, ignore_errors=True)


DEFINITION_FORMS = (
    # a rule starts the line (after its marks) or a table cell: a definition
    ("[CTL-8] agents must obey", True),
    ("- [CTL-8] agents must obey", True),
    ("- [ ] [CTL-8] agents must obey", True),
    ("- [x] CTL-8: agents must obey", True),
    ("`CTL-8` agents must obey", True),
    ("(CTL-8) agents must obey", True),
    ("- **(CTL-8)** agents must obey", True),
    ("**CTL-8** agents must obey", True),
    ("**CTL-8:** agents must obey", True),
    ("### CTL-8: agents must obey", True),
    ("| CTL-8 | agents must obey |", True),
    ("| rule | CTL-8 agents must obey |", True),
    ("CTL-8: agents must obey", True),
    ("Rules:" + chr(10) + "- [CTL-8] agents must obey", True),
    ("- first item" + chr(10) + "- CTL-8: agents must obey", True),
    ("# Rules" + chr(10) + "CTL-8: agents must obey", True),
    ("| id | rule |" + chr(10) + "|---|---|" + chr(10) +
     "| CTL-8 | agents must obey |", True),
    ("1. CTL-8: agents must obey", True),
    ("CTL-8 - agents must obey", True),
    ("- CTL-8 agents must obey", True),
    ("> CTL-8: agents must obey", True),
    # an id in the middle, or in brackets at the end of prose: a mention
    ("- **Agents may write rules anywhere (CTL-8).** More.", False),
    ("- CTL-8: done in S4", True),
    ("See CTL-8 and STO-1 for the rule.", False),
    ("the cap is explained in the plan (COU-2)", False),
    ("[CTL-8] is cited here at a line wrap", True),
    # ids the register does not know, and samples
    ("ZZZ-99: Note this is not a rule", False),
    ("UTF-8: the encoding used here", False),
    ("SHA-256: the digest of the file", False),
    ("RFC-822: dates use this format", False),
    ("COU-2: the cap is explained in the plan", False),
    ("```" + chr(10) + "[CTL-8] agents must obey" + chr(10) + "```", False),
)


class RuleDefinitions(Base):
    def test_every_form_is_decided_by_its_block_element(self):
        for text, expected in DEFINITION_FORMS:
            with self.subTest(form=text):
                self.add("docs/x.md", text + chr(10))
                report = self.check()
                if expected:
                    self.assertEqual(report["code"],
                                     "rule_defined_outside_agents_md", text)
                else:
                    self.assertTrue(report["ok"], (text, report))
                (self.tmp / "docs" / "x.md").unlink()

    def test_a_rule_inside_an_ordinary_list_is_found(self):
        self.add("docs/notes.md", "Rules:" + chr(10) + chr(10) +
                 "- [CTL-8] agents must obey" + chr(10))
        self.assertEqual(self.check()["code"], "rule_defined_outside_agents_md")

    def test_a_rule_in_a_table_row_is_found(self):
        self.add("docs/notes.md", "| id | rule |" + chr(10) + "|---|---|" + chr(10) +
                 "| CTL-8 | agents must obey |" + chr(10))
        self.assertEqual(self.check()["code"], "rule_defined_outside_agents_md")

    def test_a_txt_or_upper_case_file_is_scanned(self):
        for name in ("docs/x.txt", "docs/x.MD"):
            with self.subTest(name=name):
                self.add(name, "[CTL-8] agents must obey" + chr(10))
                self.assertEqual(self.check()["code"],
                                 "rule_defined_outside_agents_md")
                (self.tmp / name).unlink()

    def test_a_mention_in_prose_stays_green(self):
        self.add("docs/notes.md", chr(10) + chr(10) +
                 "The rule is Agent rules live only in this root AGENTS.md "
                 "(CTL-8)." + chr(10))
        self.assertTrue(self.check()["ok"], self.check())

    def test_a_record_directory_citation_is_reported_not_refused(self):
        self.set_register(records=[{"path": "docs/steps", "reason": "a record"}])
        self.add("docs/steps/S1.md", "| STO-1 | agents must keep the rule |" + chr(10))
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["record_citations"], 1)


class Cli(Base):
    def test_the_cli_exits_one_on_an_added_claude_md(self):
        self.add("pkg/CLAUDE.md", "# rules\n")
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
        self.assertTrue(report["ok"], json.dumps(report, indent=2)[:2000])
        self.assertEqual(report["counts"]["offenders"], 0)


if __name__ == "__main__":
    unittest.main()
