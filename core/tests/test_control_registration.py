#!/usr/bin/env python3
"""Wave 2 part A: what the registry can hold, and what it must not claim.

The registry's unit is a python module with a `__main__` guard whose refusal
prints a code (CTL-1 R11). These tests pin three consequences of the inventory in
`docs/steps/S4.md`:

- the interface-freeze CLI names its refusal code, so its seed can name one;
- the registered entry agrees with the module's marker and names a real test;
- no exemption still promises that a later wave will register it — an exemption
  is a lasting reason, not a deferral.
"""
import ast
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
FREEZE_MODULE = ROOT / "core" / "interface_freeze.py"
REGISTRY = ROOT / "docs" / "controls" / "registry" / "core__interface_freeze.json"
EXEMPT = ROOT / "docs" / "controls" / "exempt"
RULE_REGISTER = ROOT / "core" / "rule_register.py"
CI = ROOT / ".github" / "workflows" / "ci.yml"
FREEZE_COMMAND = "python core/interface_freeze.py --check --base $env:BVH_BASE_SHA"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FreezeRefusal(unittest.TestCase):
    def test_the_cli_names_the_code_of_its_refusal(self):
        """A seed can name an exact code only if the CLI prints one."""
        temporary = Path(tempfile.mkdtemp(prefix="w2a-freeze-"))
        try:
            (temporary / "docs" / "baseline").mkdir(parents=True)
            (temporary / "docs" / "baseline" / "interface-freeze.json").write_text(
                json.dumps({"version": 3, "frozen_at": "2026-12-22T00:00:00",
                            "combined": "0" * 64,
                            "definitions": {"table:events": "0" * 64}},
                           indent=2, sort_keys=True),
                encoding="utf-8")
            run = subprocess.run(
                [sys.executable, str(FREEZE_MODULE), "--check", "--root", str(ROOT),
                 "--freeze", str(temporary / "docs" / "baseline" /
                                 "interface-freeze.json"), "--base", ""],
                capture_output=True, text=True, timeout=300)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual(report["code"], "changed_without_note")
            self.assertEqual(report["code"], report["reason"])
        finally:
            shutil.rmtree(temporary, ignore_errors=True)


class RegisteredEntry(unittest.TestCase):
    def document(self):
        return json.loads(REGISTRY.read_text(encoding="utf-8"))

    def test_the_entry_agrees_with_the_module_marker(self):
        entry = self.document()["controls"][0]
        module = load(FREEZE_MODULE, "_freeze_under_test")
        self.assertIn(entry["id"], module.CONTROLS)
        self.assertEqual(entry["module"], "core/interface_freeze.py")
        self.assertEqual(entry["state"], "live")
        self.assertEqual(entry["seed"]["expect_code"], "changed_without_note")

    def test_the_entry_names_a_test_that_exists(self):
        entry = self.document()["controls"][0]
        path, cls, method = entry["acceptance_test"].split("::")
        text = (ROOT / path).read_text(encoding="utf-8")
        self.assertIn("class %s" % cls, text)
        self.assertIn("def %s" % method, text)

    def test_the_entry_point_is_the_module_and_its_own_arguments(self):
        entry = self.document()["controls"][0]
        self.assertEqual(entry["entry_point"][1], "{repo}/core/interface_freeze.py")
        self.assertNotIn("{tree}", entry["entry_point"][1])
        self.assertNotEqual(entry["seed"].get("args"), entry["twin"].get("args"))


class Exemptions(unittest.TestCase):
    BANNED = ("wave 2", "S2 registers its control")

    def test_no_exemption_promises_a_later_registration(self):
        promises = []
        for path in sorted(EXEMPT.glob("*.json")):
            document = json.loads(path.read_text(encoding="utf-8"))
            reason = document.get("reason") or ""
            self.assertTrue(reason.strip(), path.name)
            for phrase in self.BANNED:
                if phrase in reason:
                    promises.append((path.name, phrase))
        self.assertEqual(promises, [],
                         "an exemption is a lasting reason; a control that wave 2 "
                         "could not seed says so and names the missing code")

    def test_a_module_that_wave_2_registered_has_no_exemption_left(self):
        self.assertFalse((EXEMPT / "core__interface_freeze.json").exists())


class CiStep(unittest.TestCase):
    def test_the_freeze_command_is_required_and_runs_alone(self):
        module = load(RULE_REGISTER, "_rule_register_under_test")
        self.assertIn(FREEZE_COMMAND, module.REQUIRED_COMMANDS)
        text = CI.read_text(encoding="utf-8")
        self.assertIn(FREEZE_COMMAND, text)
        lines = [line.strip() for line in text.splitlines()]
        index = lines.index(FREEZE_COMMAND)
        self.assertEqual(lines[index + 1],
                         "if ($LASTEXITCODE -ne 0) { exit 1 }")
        self.assertTrue(lines[index - 1].startswith("run:"),
                        "the command is the first line of its own step")


class RefusalCodes(unittest.TestCase):
    """The three CLIs that shipped without a code now print one (CTL-1 R11).

    The refusal, its exit status and its text are unchanged; a JSON code is
    added beside them so a seed can name the exact one. Each case is the same
    violation its registry seed uses.
    """

    def run_cli(self, argv):
        return subprocess.run([sys.executable, *argv], capture_output=True,
                              text=True, timeout=300)

    def test_the_agent_file_scan_names_its_code(self):
        temporary = Path(tempfile.mkdtemp(prefix="w2a-paths-"))
        try:
            (temporary / "pkg").mkdir()
            (temporary / "pkg" / "CLAUDE.md").write_text("# rules\n",
                                                         encoding="utf-8")
            run = self.run_cli([str(ROOT / "core" / "paths.py"),
                                "--scan-agent-files", str(temporary)])
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn("agent rule file outside", run.stdout)
            report = json.loads(run.stdout[run.stdout.index("{"):])
            self.assertEqual(report["code"], "agent_rule_file_outside")
        finally:
            shutil.rmtree(temporary, ignore_errors=True)

    def test_the_preflight_names_its_code(self):
        temporary = Path(tempfile.mkdtemp(prefix="w2a-preflight-"))
        try:
            lock = {"schema": "bvh.versions/v1", "components": {
                "kimi_code": {"version": "2.10.1", "licence": "proprietary"},
                "superpowers": {"version": "7.0.1", "licence": "MIT"},
                "gitleaks": {"version": "8.28.0", "licence": "MIT",
                             "sha256": "a" * 64},
                "python": {"version": "3.10", "licence": "PSF-2.0"}}}
            seen = {"kimi_code": {"version": "2.10.1", "sha256": None},
                    "superpowers": {"version": "7.0.1", "sha256": None},
                    "gitleaks": {"version": "8.29.0", "sha256": "a" * 64},
                    "python": {"version": "3.10.5", "sha256": None}}
            (temporary / "lock.json").write_text(json.dumps(lock),
                                                 encoding="utf-8")
            (temporary / "seen.json").write_text(json.dumps(seen),
                                                 encoding="utf-8")
            run = self.run_cli([str(ROOT / "core" / "preflight.py"),
                                "--lock", str(temporary / "lock.json"),
                                "--observed", str(temporary / "seen.json"),
                                "--json"])
            self.assertEqual(run.returncode, 4, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["code"], "preflight_refused")
        finally:
            shutil.rmtree(temporary, ignore_errors=True)

    def test_the_count_floor_names_its_code(self):
        temporary = Path(tempfile.mkdtemp(prefix="w2a-floor-"))
        try:
            base = {"s": {"failed": 0, "ran": 5, "skipped": 0}}
            short = {"s": {"failed": 0, "ran": 1, "skipped": 0}}
            (temporary / "base.json").write_text(json.dumps(base),
                                                 encoding="utf-8")
            (temporary / "short.json").write_text(json.dumps(short),
                                                  encoding="utf-8")
            run = self.run_cli([str(ROOT / "scripts" / "check_baseline.py"),
                                "--baseline", str(temporary / "base.json"),
                                "--current", str(temporary / "short.json")])
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn("ran 1 < baseline 5", run.stdout)
            self.assertEqual(json.loads(run.stdout[run.stdout.index("{"):])["code"],
                             "baseline_below_floor")
        finally:
            shutil.rmtree(temporary, ignore_errors=True)


class StrayPowerShell(unittest.TestCase):
    """No child may write PowerShell's module cache into the checkout.

    PowerShell without LOCALAPPDATA writes `Microsoft/Windows/PowerShell`
    beside its working directory — for the WMI launcher, the checkout. The
    launcher's environment is minimal on purpose, so it carries a scratch one.
    """

    def test_the_wmi_launcher_gives_powershell_a_scratch_appdata(self):
        source = (ROOT / "harnesses" / "kimi-code" / "delegate" /
                  "delegate.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        launcher = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            names = {inner.id for inner in ast.walk(node)
                     if isinstance(inner, ast.Name)}
            if "_WMI_CREATE_PS" in names:
                launcher = node
                break
        self.assertIsNotNone(launcher, "the WMI launcher is not in the module")
        assigned = set()
        for inner in ast.walk(launcher):
            if not isinstance(inner, ast.Assign):
                continue
            for target in inner.targets:
                if isinstance(target, ast.Subscript) and \
                        isinstance(target.slice, ast.Constant):
                    assigned.add(target.slice.value)
        self.assertIn("LOCALAPPDATA", assigned)
        self.assertIn("APPDATA", assigned)


if __name__ == "__main__":
    unittest.main()
