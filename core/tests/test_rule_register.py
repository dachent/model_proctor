#!/usr/bin/env python3
"""core/rule_register.py: the register is the root file's, and CI cannot be switched off.

CTL-7 (5 #5; AG, SoT D9). Round 2 adds: the workflow is read as structure (a
comment is a comment), the required commands must be present and unconditional,
`core/tests` must be in the suite list, the required job cannot be renamed, the
register's text is the root file's own wording, the rule ids are a fixed set, and
the control ids are fixed too.
"""
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "rule_register.py"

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


def load():
    spec = importlib.util.spec_from_file_location("_rule_register_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rule(**over):
    base = {
        "id": "agent-rules-single-file", "rank": 1, "cites": "CTL-8",
        "locator": {"heading": "Conventions",
                    "quote": "Agent rules live only in this root `AGENTS.md`"},
        "text": "Agent rules live only in this root `AGENTS.md` (CTL-8).",
        "config_key": None, "required_value": None, "default_source": None,
    }
    base.update(over)
    return base


def rules():
    return [
        rule(config_key="agent_rules.scanned_names",
             required_value=["AGENTS.MD", "CLAUDE.MD"],
             default_source={"module": "core/paths.py", "attr": "AGENT_RULE_NAMES"}),
        rule(id="one-write-path", rank=2, cites="STO-1",
             locator={"heading": "Commands",
                      "quote": "the one write-path source (STO-1)"},
             text="`core/paths.py` — the one write-path source (STO-1)"),
        rule(id="python-version", rank=3, cites=None,
             locator={"heading": "Conventions",
                      "quote": "Python 3.10, standard library only for "
                               "control-plane logic"},
             text="Python 3.10, standard library only for control-plane logic.",
             config_key="ci.python_version", required_value="3.10",
             default_source={"ci": "ci.python_version"}),
        rule(id="required-check-name", rank=4, cites=None,
             locator={"heading": "Commands",
                      "quote": "CI: GitHub Actions runs every suite on "
                               "`windows-latest` on push/PR to main"},
             text="CI: GitHub Actions runs every suite on `windows-latest` on "
                  "push/PR to main",
             config_key="ci.required_job", required_value="suites",
             default_source={"ci": "ci.required_job"}),
        rule(id="baseline-floor", rank=5, cites=None,
             locator={"heading": "Ported rules (argus-pilot, S-IMP)",
                      "quote": "Every test directory is listed in"},
             text="Every test directory is listed in `.github/workflows/ci.yml`, "
                  "and `docs/baseline/baseline.json` carries the floor.",
             config_key="ci.suite_list", required_value=SUITES,
             default_source={"ci": "ci.suite_list"}),
        rule(id="windows-runner", rank=6, cites=None,
             locator={"heading": "Commands", "quote": "the control plane is"},
             text="the control plane is Windows-native; green on ubuntu would lie",
             config_key="ci.runs_on", required_value="windows-latest",
             default_source={"ci": "ci.runs_on"}),
    ]


def ci_text(version="3.10", suite_list=None, job_name=None, runs_on="windows-latest",
            comment_version=None, comment_runs_on=None, drop=None,
            conditional=None, comment_out_baseline=False, trigger=True,
            command_shape=None, freeze_env="pinned", registry_env="both"):
    """A workflow in the required shape: one command per step, two lines each."""
    suites = suite_list or SUITES
    suite_lines = chr(10).join('            "%s",' % s for s in suites)
    out = "name: CI" + chr(10) + chr(10) + "on:" + chr(10) + "  push:" + chr(10) + \
          "    branches: [main]" + chr(10)
    if trigger:
        out += "  pull_request:" + chr(10) + '    branches: [main, "integration/**"]' + chr(10)
    out += chr(10) + "jobs:" + chr(10) + "  suites:" + chr(10)
    if job_name:
        out += "    name: %s" % job_name + chr(10)
    if comment_runs_on:
        out += "    # runs-on: %s" % comment_runs_on + chr(10)
    out += "    runs-on: %s" % runs_on + chr(10) + "    timeout-minutes: 20" + chr(10)
    out += "    steps:" + chr(10)
    out += "      - uses: actions/checkout@v4" + chr(10)
    out += "      - uses: actions/setup-python@v5" + chr(10) + "        with:" + chr(10)
    if comment_version:
        out += '          # was python-version: "%s"' % comment_version + chr(10)
    out += '          python-version: "%s"' % version + chr(10)
    out += ("      - name: Suite matrix" + chr(10) + "        shell: pwsh" + chr(10) +
            "        run: |" + chr(10) + "          $suites = @(" + chr(10) +
            suite_lines + chr(10) + "          )" + chr(10))
    check = "          if ($LASTEXITCODE -ne 0) { exit 1 }" + chr(10)
    steps = [
        ("Control registry", "python core/control_registry.py --check", True),
        ("Rule register", "python core/rule_register.py --check", False),
        ("Frozen schema and interfaces (S2-IF)",
         "python core/interface_freeze.py --check --base $env:BVH_BASE_SHA",
         "freeze"),
        ("Placement", "python core/placement.py --check", False),
        ("Seed runner", "python core/seed_runner.py --all", False),
        ("Baseline floor", "python scripts/check_baseline.py --baseline "
                           "docs/baseline/baseline.json --current current-counts.json",
         False),
    ]
    for name, command, wants_base in steps:
        if command == drop:
            continue
        if command == comment_out_baseline:
            continue
        out += "      - name: %s" % name + chr(10) + "        shell: pwsh" + chr(10)
        if wants_base is True:
            out += "        env:" + chr(10)
            out += ("          BVH_BASE_SHA: ${{ github.event.pull_request.base.sha }}"
                    + chr(10))
            if registry_env != "no-push":
                out += ("          BVH_BASE_SHA_PUSH: "
                        "${{ github.event.before }}" + chr(10))
        elif wants_base == "freeze" and freeze_env != "none":
            # The freeze step carries the base alone: it reads it as an argument.
            out += "        env:" + chr(10)
            value = ("${{ github.event.pull_request.base.sha }}"
                     if freeze_env == "pinned" else freeze_env)
            out += "          BVH_BASE_SHA: %s" % value + chr(10)
        if command == conditional:
            out += "        if: always()" + chr(10)
        out += "        run: |" + chr(10)
        if command_shape == "bare" and command == steps[0][1]:
            out += "          " + command + chr(10)
            continue
        out += "          " + command + chr(10) + check
    if comment_out_baseline is True:
        pass
    return out


REGISTRY = json.dumps({"schema": "bvh.controls/1", "controls": [
    {"id": "ctl-x-one", "requirement": "CTL-1", "owner_step": "S4",
     "module": "tool.py", "state": "live",
     "entry_point": ["python", "{repo}/tool.py"],
     "seed": {"files": {"d": "BAD"}, "args": ["{tree}/d"], "expect_exit": 1,
              "expect_code": "refused"},
     "twin": {"files": {"d": "GOOD"}, "args": ["{tree}/d"], "expect_exit": 0},
     "acceptance_test": "core/tests/test_stub.py::Stub::test_ok"}]}, indent=2)


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl7-"))
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        (self.tmp / "core").mkdir()
        (self.tmp / "core" / "paths.py").write_text(PATHS, encoding="utf-8",
                                                    newline="")
        (self.tmp / "AGENTS.md").write_text(AGENTS, encoding="utf-8", newline="")
        (self.tmp / "docs" / "controls" / "registry").mkdir(parents=True)
        (self.tmp / "docs" / "controls" / "registry" / "tool.json").write_text(
            json.loads(REGISTRY)["controls"] and json.dumps(
                {"schema": "bvh.controls.registry/1", "module": "tool.py",
                 "controls": json.loads(REGISTRY)["controls"]}, indent=2),
            encoding="utf-8", newline="")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, ci=None, rules_=None):
        (self.tmp / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
        (self.tmp / ".github" / "workflows" / "ci.yml").write_text(
            ci if ci is not None else ci_text(), encoding="utf-8", newline="")
        (self.tmp / "docs" / "controls" / "rule-register.json").write_text(
            json.dumps({"schema": "bvh.rules/1",
                        "rules": rules_ if rules_ is not None else rules(),
                        "rule_ids": ["CTL-8", "STO-1"],
                        "control_ids": ["ctl-x-one"], "records": []}, indent=2),
            encoding="utf-8", newline="")

    def check(self, ci=None, rules_=None):
        self.write(ci=ci, rules_=rules_)
        return self.mod.check(root=self.tmp)


class Locator(Base):
    def test_the_clean_register_is_green(self):
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["rules"], 6)
        self.assertEqual(report["keyed"], 5)

    def test_a_rule_whose_quote_is_missing_is_outside_the_root_file(self):
        broken = rule(locator={"heading": "Conventions",
                               "quote": "a rule nobody wrote in the root file"})
        report = self.check(rules_=[broken] + rules()[1:])
        self.assertEqual(report["code"], "rule_outside_agents_md")

    def test_a_rule_citing_an_id_the_root_file_never_names_is_outside(self):
        report = self.check(rules_=[rule(cites="GOV-9")] + rules()[1:])
        self.assertEqual(report["code"], "rule_id_outside_agents_md")

    def test_two_headings_with_the_same_name_are_ambiguous(self):
        body = (self.tmp / "AGENTS.md").read_text(encoding="utf-8")
        extra = chr(10) + "## Conventions" + chr(10) + chr(10) + \
                "- Python 3.10, standard library only for control-plane logic." \
                + chr(10)
        (self.tmp / "AGENTS.md").write_text(body + extra, encoding="utf-8",
                                            newline="")
        self.assertEqual(self.check()["code"], "rule_outside_agents_md")

    def test_the_register_text_must_be_the_root_files_wording(self):
        report = self.check(rules_=[rule(text="agent rules may live anywhere")]
                            + rules()[1:])
        self.assertEqual(report["code"], "rule_text_not_in_agents")


class KeyedDefault(Base):
    def test_a_default_that_contradicts_the_key_is_refused(self):
        report = self.check(ci=ci_text(version="3.11"))
        self.assertEqual(report["code"], "default_contradicts_rule")

    def test_a_comment_that_mentions_the_old_value_does_not_satisfy_it(self):
        report = self.check(ci=ci_text(version="3.11", comment_version="3.10"))
        self.assertEqual(report["code"], "default_contradicts_rule")

    def test_a_commented_out_runner_does_not_satisfy_the_rule(self):
        report = self.check(ci=ci_text(runs_on="ubuntu-latest",
                                       comment_runs_on="windows-latest"))
        self.assertEqual(report["code"], "default_contradicts_rule")

    def test_the_matching_default_is_green(self):
        self.assertTrue(self.check()["ok"])

    def test_a_missing_module_attribute_is_refused(self):
        broken = rule(config_key="agent_rules.scanned_names",
                      required_value=["AGENTS.MD"],
                      default_source={"module": "core/paths.py", "attr": "NOPE"})
        report = self.check(rules_=[broken] + rules()[1:])
        self.assertEqual(report["code"], "default_source_missing")


class Workflow(Base):
    def test_a_command_that_shares_its_step_is_red(self):
        text = ci_text().replace(
            "      - name: Rule register" + chr(10) + "        shell: pwsh" + chr(10),
            "      - name: Rule register" + chr(10) + "        shell: pwsh" + chr(10))
        text = text.replace(
            "          python core/rule_register.py --check" + chr(10),
            "          exit 0" + chr(10) +
            "          python core/rule_register.py --check" + chr(10), 1)
        report = self.check(ci=text)
        self.assertEqual(report["code"], "ci_command_not_alone")

    def test_the_pull_request_trigger_is_required(self):
        report = self.check(ci=ci_text(trigger=False))
        self.assertEqual(report["code"], "ci_trigger_missing")

    def test_the_base_env_values_are_pinned(self):
        text = ci_text().replace(
            "          BVH_BASE_SHA: ${{ github.event.pull_request.base.sha }}",
            "          BVH_BASE_SHA: ${{ github.event.before }}", 1)
        report = self.check(ci=text)
        self.assertEqual(report["code"], "ci_base_env_value")

    def test_the_registry_step_needs_both_base_keys(self):
        # Without the push key a push to main compares HEAD with itself,
        # and a dropped pending row passes.
        text = ci_text(registry_env="no-push")
        report = self.check(ci=text)
        self.assertEqual(report["code"], "ci_base_env_missing")
        self.assertIn("BVH_BASE_SHA_PUSH", report["detail"])

    def test_the_freeze_step_pins_the_base_expression(self):
        text = ci_text(freeze_env="${{ github.sha }}")
        self.assertEqual(self.check(ci=text)["code"], "ci_base_env_value")

    def test_the_freeze_step_may_not_carry_an_empty_base(self):
        text = ci_text(freeze_env="")
        self.assertEqual(self.check(ci=text)["code"], "ci_base_env_value")

    def test_every_step_that_reads_the_base_needs_the_env_block(self):
        text = ci_text(freeze_env="none")
        self.assertEqual(self.check(ci=text)["code"], "ci_base_env_missing")

    def test_a_workflow_without_the_required_job_names_the_code(self):
        text = ci_text().replace("  suites:" + chr(10), "  gates:" + chr(10), 1)
        self.assertEqual(self.check(ci=text)["code"], "ci_job_missing")

    def test_a_locator_that_is_not_an_object_is_rule_register_shape(self):
        self.write()
        register = self.tmp / "docs" / "controls" / "rule-register.json"
        document = json.loads(register.read_text(encoding="utf-8"))
        document["rules"][0]["locator"] = "not an object"
        register.write_text(json.dumps(document), encoding="utf-8", newline="")
        report = self.mod.check(root=self.tmp)
        self.assertEqual(report["code"], "rule_register_shape")

    def test_a_registry_file_without_an_id_is_refused_by_name(self):
        self.write()
        target = self.tmp / "docs" / "controls" / "registry" / "tool.json"
        target.write_text(json.dumps({"schema": "bvh.controls.registry/1",
                                      "module": "tool.py",
                                      "controls": [{"module": "tool.py"}]}),
                          encoding="utf-8", newline="")
        report = self.mod.check(root=self.tmp)
        self.assertEqual(report["code"], "control_registry_shape")

    def test_an_empty_registry_file_is_refused_by_name(self):
        self.write()
        target = self.tmp / "docs" / "controls" / "registry" / "tool.json"
        target.write_text("", encoding="utf-8")
        report = self.mod.check(root=self.tmp)
        self.assertEqual(report["code"], "control_registry_shape")

    def test_a_missing_gate_command_is_ci_red(self):
        report = self.check(ci=ci_text(drop="python core/seed_runner.py --all"))
        self.assertEqual(report["code"], "ci_command_missing")

    def test_a_conditional_gate_command_is_ci_red(self):
        report = self.check(ci=ci_text(conditional="python core/placement.py "
                                                   "--check"))
        self.assertEqual(report["code"], "ci_command_conditional")

    def test_a_commented_out_baseline_is_ci_red(self):
        text = ci_text().replace(
            "          python scripts/check_baseline.py",
            "          # python scripts/check_baseline.py", 1)
        report = self.check(ci=text)
        self.assertEqual(report["code"], "ci_command_missing")

    def test_core_tests_must_be_in_the_suite_list(self):
        report = self.check(ci=ci_text(suite_list=[s for s in SUITES
                                                   if s != "core/tests"]))
        self.assertEqual(report["code"], "ci_suite_missing")

    def test_the_required_job_cannot_be_renamed(self):
        report = self.check(ci=ci_text(job_name="other"))
        self.assertEqual(report["code"], "ci_job_renamed")

    def test_an_unreadable_workflow_is_refused(self):
        report = self.check(ci="jobs:\n\tsuites:\n")
        self.assertEqual(report["code"], "ci_unreadable")

    def test_a_flow_collection_this_reader_does_not_understand_is_refused(self):
        report = self.check(ci=ci_text().replace("steps:", "steps: {a: b}\n#"))
        self.assertEqual(report["code"], "ci_unreadable")


class Shape(Base):
    def test_duplicate_ranks_are_refused(self):
        report = self.check(rules_=[dict(rules()[0], rank=2)] + rules()[1:])
        self.assertEqual(report["problems"][0]["code"], "rule_rank_duplicate")

    def test_a_rule_may_not_disappear_from_the_register(self):
        report = self.check(rules_=rules()[:5])
        self.assertEqual(report["code"], "rule_set_mismatch")

    def test_the_control_ids_come_from_the_registry_folder(self):
        self.write()
        report = self.mod.check(root=self.tmp)
        self.assertEqual(report["control_ids"], ["ctl-x-one"])


class RealRegister(unittest.TestCase):
    def test_this_repository_register_is_green(self):
        mod = load()
        report = mod.check(root=ROOT)
        self.assertTrue(report["ok"], json.dumps(report, indent=2)[:2000])
        self.assertEqual(report["rules"], 6)
        self.assertGreaterEqual(report["keyed"], 5)


if __name__ == "__main__":
    unittest.main()
