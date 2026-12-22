#!/usr/bin/env python3
"""core/seed_runner.py: a broken seed is not live, and the inert set is frozen.

CTL-1, plan R10/R11 and the S4 row ("inert set frozen before run, tolerance 0;
broken seed not counted live"). The fixture tree holds a tiny shipped CLI, a
registry with one control, and the frozen inert set; each case changes one thing
so the refusal it proves is the only difference.

The real registry is never run from here: an acceptance test that ran the whole
registry would re-enter this runner from inside it.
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
MODULE = ROOT / "core" / "seed_runner.py"

TOOL = '''CONTROLS = ("ctl-x-one",)

import json
import sys


def main():
    text = open("data.json", encoding="utf-8").read()
    if "BAD" in text:
        print(json.dumps({"ok": False, "code": "refused", "detail": "seeded"}))
        return 1
    print(json.dumps({"ok": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

STUB_TEST = '''import unittest


class Stub(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)

    def test_red(self):
        self.assertTrue(False)
'''


def load():
    spec = importlib.util.spec_from_file_location("_seed_runner_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def entry(**over):
    base = {
        "id": "ctl-x-one",
        "requirement": "CTL-1",
        "owner_step": "S4",
        "module": "core/mod.py",
        "state": "live",
        "entry_point": ["python", "{repo}/core/mod.py"],
        "seed": {"files": {"data.json": "BAD"}, "expect_exit": 1,
                 "expect_code": "refused"},
        "twin": {"files": {"data.json": "GOOD"}, "expect_exit": 0},
        "acceptance_test": "core/tests/test_stub.py::Stub::test_ok",
    }
    base.update(over)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl1-run-"))
        (self.tmp / "core" / "tests").mkdir(parents=True)
        (self.tmp / "core" / "mod.py").write_text(TOOL, encoding="utf-8")
        (self.tmp / "core" / "tests" / "test_stub.py").write_text(STUB_TEST,
                                                                  encoding="utf-8")
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        self.entries = [entry()]
        self.frozen = []
        os.environ.pop(self.mod.ACTIVE_ENV, None)

    def tearDown(self):
        os.environ.pop(self.mod.ACTIVE_ENV, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, entries=None, frozen=None):
        (self.tmp / "docs" / "controls" / "registry.json").write_text(json.dumps(
            {"schema": "bvh.controls/1",
             "controls": entries if entries is not None else self.entries},
            indent=2), encoding="utf-8")
        (self.tmp / "docs" / "controls" / "inert.json").write_text(json.dumps(
            {"schema": "bvh.inert-freeze/1", "frozen_at": "2026-12-22T00:00:00",
             "controls": frozen if frozen is not None else self.frozen},
            indent=2), encoding="utf-8")

    def run_all(self, run_at_tests=True):
        self.write()
        return self.mod.run(self.tmp, workdir=str(self.tmp / "work"),
                            run_at_tests=run_at_tests)


class CleanRun(Base):
    def test_a_live_control_passes_its_seed_twin_and_acceptance_test(self):
        report = self.run_all()
        self.assertTrue(report.ok(), report.as_dict())
        self.assertEqual(len(report.live()), 1)
        self.assertEqual(report.results[0].seed, "ok")
        self.assertEqual(report.results[0].twin, "ok")
        self.assertEqual(report.results[0].at_test, "ok")

    def test_the_report_counts_the_three_legs(self):
        document = self.run_all().as_dict()
        self.assertEqual(document["controls"], 1)
        self.assertEqual(document["live"], 1)
        self.assertEqual(document["inert"], 0)


FROZEN = [{"id": "ctl-x-one", "reason": "fixture", "owner": "S4"}]


class BrokenSeed(Base):
    def test_a_seed_that_passes_on_its_violation_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(seed={"files": {"data.json": "GOOD"},
                                    "expect_exit": 1, "expect_code": "refused"})]
        report = self.run_all()
        self.assertFalse(report.ok())
        self.assertEqual(report.code, "seed_passed_on_violation")
        self.assertFalse(report.results[0].live)
        self.assertIn("ctl-x-one", report.inert())

    def test_a_seed_that_fails_with_another_code_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(seed={"files": {"data.json": "BAD"},
                                    "expect_exit": 1, "expect_code": "other"})]
        report = self.run_all()
        self.assertEqual(report.code, "expected_code_mismatch")
        self.assertFalse(report.results[0].live)

    def test_a_clean_twin_that_fails_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(twin={"files": {"data.json": "BAD"},
                                    "expect_exit": 0})]
        report = self.run_all()
        self.assertEqual(report.code, "clean_twin_failed")
        self.assertFalse(report.results[0].live)

    def test_an_acceptance_test_that_fails_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(acceptance_test="core/tests/test_stub.py::Stub::test_red")]
        report = self.run_all()
        self.assertEqual(report.code, "acceptance_test_failed")
        self.assertFalse(report.results[0].live)

    def test_a_missing_acceptance_test_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(acceptance_test="core/tests/test_stub.py::Stub::"
                                               "test_does_not_exist")]
        report = self.run_all()
        self.assertFalse(report.ok())
        self.assertFalse(report.results[0].live)


class ShippedEntry(Base):
    def test_a_seed_that_calls_the_gate_function_is_refused(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(entry_point=["python", "-c",
                                           "from core.gate_base import read_required"])]
        report = self.run_all()
        self.assertEqual(report.code, "entry_point_not_shipped")
        self.assertIn("gate function", report.results[0].detail)

    def test_a_module_entry_point_is_refused(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(entry_point=["python", "-m", "core.mod"])]
        report = self.run_all()
        self.assertEqual(report.code, "entry_point_not_shipped")


class Freeze(Base):
    def test_an_inert_control_that_is_not_frozen_is_refused(self):
        self.entries = [entry(seed={"files": {"data.json": "GOOD"},
                                    "expect_exit": 1, "expect_code": "refused"})]
        self.frozen = []
        report = self.run_all()
        codes = [row["code"] for row in report.problems]
        self.assertIn("inert_unfrozen", codes)
        self.assertEqual(report.code, "inert_unfrozen")

    def test_a_frozen_control_that_is_live_is_refused(self):
        self.frozen = [{"id": "ctl-x-one", "reason": "load-sensitive",
                        "owner": "S4"}]
        report = self.run_all()
        self.assertEqual(report.code, "inert_stale")
        self.assertIn("inert_stale", [row["code"] for row in report.problems])

    def test_a_deferred_control_is_inert_and_frozen(self):
        self.entries = [entry(state="deferred", defer_reason="owner record pending")]
        self.frozen = [{"id": "ctl-x-one", "reason": "deferred:S7a", "owner": "S7a"}]
        report = self.run_all()
        self.assertTrue(report.ok(), report.as_dict())
        self.assertFalse(report.results[0].live)
        self.assertEqual(report.results[0].reason, "deferred:S4")

    def test_a_freeze_that_changes_during_the_run_is_refused(self):
        self.write()
        calls = {"n": 0}
        original = self.mod.load_freeze

        def flapping(path):
            calls["n"] += 1
            ids, _digest = original(path)
            return ids, f"digest-{calls['n']}"

        self.mod.load_freeze = flapping
        try:
            report = self.mod.run(self.tmp, workdir=str(self.tmp / "work"),
                                  run_at_tests=False)
        finally:
            self.mod.load_freeze = original
        self.assertIn("freeze_changed_during_run",
                      [row["code"] for row in report.problems])
        self.assertFalse(report.ok())

    def test_a_missing_freeze_is_refused_with_the_counts(self):
        self.write()
        (self.tmp / "docs" / "controls" / "inert.json").unlink()
        with self.assertRaises(self.mod.gate_base.InputRefused) as ctx:
            self.mod.run(self.tmp, workdir=str(self.tmp / "work"),
                         run_at_tests=False)
        self.assertEqual(ctx.exception.code, "inputs_incomplete")
        self.assertEqual(ctx.exception.counts["failed"], 1)

    def test_a_freeze_entry_without_reason_is_refused(self):
        self.frozen = [{"id": "ctl-x-one"}]
        self.write()
        with self.assertRaises(self.mod.SeedRefused) as ctx:
            self.mod.load_freeze(self.tmp / "docs" / "controls" / "inert.json")
        self.assertEqual(ctx.exception.code, "freeze_shape")


class Recursion(Base):
    def test_a_nested_runner_does_not_run_acceptance_tests(self):
        self.write()
        os.environ[self.mod.ACTIVE_ENV] = "1"
        with self.assertRaises(self.mod.SeedRefused) as ctx:
            self.mod.run(self.tmp, workdir=str(self.tmp / "work"), run_at_tests=True)
        self.assertEqual(ctx.exception.code, "seed_runner_recursion")


class Cli(Base):
    def test_the_cli_exits_one_on_a_broken_seed(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(seed={"files": {"data.json": "GOOD"},
                                    "expect_exit": 1, "expect_code": "refused"})]
        self.write()
        run = subprocess.run(
            [sys.executable, str(MODULE), "--all", "--root", str(self.tmp),
             "--no-at-tests", "--workdir", str(self.tmp / "work")],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        document = json.loads(run.stdout)
        self.assertEqual(document["code"], "seed_passed_on_violation")
        self.assertEqual(document["controls"], 1)


if __name__ == "__main__":
    unittest.main()
