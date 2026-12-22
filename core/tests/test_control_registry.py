#!/usr/bin/env python3
"""core/control_registry.py: an unregistered control turns CI red (CTL-1).

Every fixture here is a temporary tree: a module that declares a control in its
`CONTROLS` tuple, a registry that lists it, and one seeded difference. The last
class runs the check on this repository, which is what CI runs.

The four directions are covered on purpose, because a rule tested only on
"added" is not tested: added (`control_unregistered`), missing
(`control_registry_dangling`), edited (a renamed marker dangles) and deleted
(the module goes, the entry dangles).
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
MODULE = ROOT / "core" / "control_registry.py"

MODULE_TEXT = 'CONTROLS = ("ctl-x-one",)\n\n\ndef main():\n    return 0\n\n\nif __name__ == "__main__":\n    raise SystemExit(main())\n'


def load():
    spec = importlib.util.spec_from_file_location("_control_registry_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def entry(entry_id="ctl-x-one", module="core/mod_a.py", **over):
    base = {
        "id": entry_id,
        "requirement": "CTL-1",
        "owner_step": "S4",
        "module": module,
        "state": "live",
        "entry_point": ["python", "{repo}/core/mod_a.py", "--check"],
        "seed": {"expect_exit": 1, "expect_code": "refused"},
        "twin": {"expect_exit": 0},
        "acceptance_test": "core/tests/test_control_registry.py::SetEquality::"
                           "test_the_clean_tree_is_green",
    }
    base.update(over)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl1-"))
        (self.tmp / "core").mkdir()
        (self.tmp / "core" / "mod_a.py").write_text(MODULE_TEXT, encoding="utf-8")
        (self.tmp / "core" / "tests").mkdir()
        (self.tmp / "core" / "tests" / "test_control_registry.py").write_text(
            "import unittest\n\n\nclass SetEquality(unittest.TestCase):\n"
            "    def test_the_clean_tree_is_green(self):\n        pass\n",
            encoding="utf-8")
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        self.write_registry([entry()])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_registry(self, entries, schema="bvh.controls/1"):
        (self.tmp / "docs" / "controls" / "registry.json").write_text(
            json.dumps({"schema": schema, "controls": entries}, indent=2),
            encoding="utf-8")

    def check(self):
        return self.mod.check(root=self.tmp)


class SetEquality(Base):
    def test_the_clean_tree_is_green(self):
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["registered"], 1)
        self.assertEqual(report["found"], 1)

    def test_an_unregistered_control_turns_the_check_red(self):
        (self.tmp / "core" / "mod_b.py").write_text(
            'CONTROLS = ("ctl-x-two",)\n', encoding="utf-8")
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "control_unregistered")
        self.assertEqual(report["unregistered_count"], 1)
        self.assertEqual(report["unregistered"][0]["id"], "ctl-x-two")
        self.assertEqual(report["unregistered"][0]["files"], ["core/mod_b.py"])

    def test_a_registered_control_with_no_marker_turns_it_red(self):
        self.write_registry([entry("ctl-x-one"), entry("ctl-x-two",
                                                       module="core/mod_a.py")])
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "control_registry_dangling")
        self.assertEqual(report["dangling"], ["ctl-x-two"])

    def test_a_deleted_control_module_leaves_a_dangling_entry(self):
        (self.tmp / "core" / "mod_a.py").unlink()
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertIn(report["code"], ("control_registry_dangling",
                                       "control_registry_shape"))

    def test_a_renamed_marker_dangles_and_orphans(self):
        (self.tmp / "core" / "mod_a.py").write_text(
            MODULE_TEXT.replace("ctl-x-one", "ctl-x-renamed"), encoding="utf-8")
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "control_unregistered")
        self.assertEqual(report["unregistered"][0]["id"], "ctl-x-renamed")

    def test_a_duplicate_id_is_refused(self):
        self.write_registry([entry(), entry()])
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "control_registry_duplicate")


class Shape(Base):
    def test_an_entry_missing_its_seed_is_refused(self):
        broken = entry()
        del broken["seed"]
        self.write_registry([broken])
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "control_registry_shape")
        self.assertIn("missing field(s) ['seed']",
                      [row["detail"] for row in report["problems"]])

    def test_an_empty_registry_file_is_refused_with_counts(self):
        (self.tmp / "docs" / "controls" / "registry.json").write_text("", encoding="utf-8")
        with self.assertRaises(self.mod.gate_base.InputRefused) as ctx:
            self.mod.load(self.tmp)
        self.assertEqual(ctx.exception.code, "inputs_incomplete")
        self.assertEqual(ctx.exception.counts["failed"], 1)

    def test_an_unknown_state_is_refused(self):
        self.write_registry([entry(state="maybe")])
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "control_registry_shape")

    def test_a_twin_expects_success_without_a_code(self):
        report = self.check()
        self.assertTrue(report["ok"], report)


class EntryPoint(Base):
    def test_a_seed_that_calls_the_gate_function_is_not_shipped(self):
        self.write_registry([entry(entry_point=[
            "python", "-c", "from core.gate_base import read_required"])])
        report = self.check()
        self.assertFalse(report["ok"])
        details = [row["code"] for row in report["problems"]]
        self.assertIn("entry_point_not_shipped", details)
        self.assertTrue(any("gate function" in row["detail"]
                            for row in report["problems"]))

    def test_a_module_argument_is_not_a_shipped_entry_point(self):
        self.write_registry([entry(entry_point=["python", "-m", "core.seed_runner"])])
        report = self.check()
        self.assertIn("entry_point_not_shipped",
                      [row["code"] for row in report["problems"]])

    def test_a_module_without_a_main_guard_is_not_shipped(self):
        (self.tmp / "core" / "lib.py").write_text('CONTROLS = ("ctl-x-one",)\n',
                                                  encoding="utf-8")
        self.write_registry([entry(entry_point=["python", "{repo}/core/lib.py"])])
        report = self.check()
        self.assertIn("entry_point_not_shipped",
                      [row["code"] for row in report["problems"]])

    def test_the_registered_module_must_declare_the_id(self):
        (self.tmp / "core" / "mod_c.py").write_text('CONTROLS = ("ctl-x-other",)\n',
                                                    encoding="utf-8")
        self.write_registry([entry(module="core/mod_c.py")])
        report = self.check()
        self.assertIn("marker_not_in_module",
                      [row["code"] for row in report["problems"]])


class Acceptance(Base):
    def test_a_missing_acceptance_test_is_refused(self):
        self.write_registry([entry(acceptance_test="core/tests/test_nope.py::A::test_b")])
        report = self.check()
        self.assertIn("acceptance_test_missing",
                      [row["code"] for row in report["problems"]])

    def test_a_malformed_acceptance_test_name_is_refused(self):
        self.write_registry([entry(acceptance_test="test_gate_base.py")])
        report = self.check()
        self.assertIn("acceptance_test_missing",
                      [row["code"] for row in report["problems"]])


class Marker(Base):
    def test_an_unparsable_module_is_reported_not_skipped(self):
        (self.tmp / "core" / "broken.py").write_text("CONTROLS = (\n", encoding="utf-8")
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertIn("control_marker_unparsable",
                      [row["code"] for row in report["problems"]])


class Cli(Base):
    def test_the_cli_exits_one_on_an_unregistered_control(self):
        (self.tmp / "core" / "mod_b.py").write_text('CONTROLS = ("ctl-x-two",)\n',
                                                    encoding="utf-8")
        run = subprocess.run(
            [sys.executable, str(MODULE), "--check", "--root", str(self.tmp),
             "--registry", "docs/controls/registry.json"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"], "control_unregistered")


class RealRegistry(unittest.TestCase):
    def test_this_repository_registry_matches_the_tree(self):
        mod = load()
        report = mod.check(root=ROOT)
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertGreaterEqual(report["registered"], 20)
        self.assertEqual(report["unregistered_count"], 0)
        self.assertEqual(report["dangling_count"], 0)


if __name__ == "__main__":
    unittest.main()
