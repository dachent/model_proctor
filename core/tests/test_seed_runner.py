#!/usr/bin/env python3
"""core/seed_runner.py: the command is the registered one, and a pass is proven.

CTL-1 (R10/R11). Round 2 adds the review's cases: a seed may not supply its own
`argv` or an entry point under its own tree, a twin must exit 0 with different
inputs, a skipped or expected-failure test is not a pass, a traceback is never
the expected failure, and every seed names an exact code.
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


def main(argv):
    text = open(argv[0], encoding="utf-8").read()
    if "BAD" in text:
        print(json.dumps({"ok": False, "code": "refused", "detail": "seeded"}))
        return 1
    print(json.dumps({"ok": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

TOOL_CRASH = '''CONTROLS = ("ctl-x-one",)

import json
import sys


def main(argv):
    print(json.dumps({"ok": False, "code": "refused"}))
    raise RuntimeError("boom")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

STUB = '''import unittest


class Stub(unittest.TestCase):
    def test_ok(self):
        pass

    def test_red(self):
        self.assertTrue(False)

    @unittest.skip("seeded skip")
    def test_skipped(self):
        pass

    @unittest.expectedFailure
    def test_xfail(self):
        self.assertTrue(False)
'''

EXEMPT = json.dumps({"schema": "bvh.control-exempt/1", "modules": []})
FROZEN = [{"id": "ctl-x-one", "reason": "fixture", "owner": "S4"}]


def write_controls(tmp, entries, exempt=(), retired=()):
    """The one-file-per-module layout: registry/<module>.json, exempt/<module>.json."""
    base = Path(tmp) / "docs" / "controls"
    (base / "registry").mkdir(parents=True, exist_ok=True)
    (base / "exempt").mkdir(parents=True, exist_ok=True)
    grouped = {}
    for row in entries:
        grouped.setdefault(row.get("module", "tool.py"), []).append(row)
    for mod, rows in grouped.items():
        stem = str(mod).replace("/", "__").replace(".py", "")
        (base / "registry" / (stem + ".json")).write_text(
            json.dumps({"schema": "bvh.controls.registry/1", "module": mod,
                        "controls": rows}, indent=2), encoding="utf-8", newline="")
    for mod, reason in exempt:
        stem = str(mod).replace("/", "__").replace(".py", "")
        (base / "exempt" / (stem + ".json")).write_text(
            json.dumps({"schema": "bvh.controls.exempt/1", "module": mod,
                        "reason": reason}, indent=2), encoding="utf-8", newline="")
    (base / "retired.json").write_text(
        json.dumps({"schema": "bvh.controls.retired/1",
                    "controls": list(retired)}, indent=2), encoding="utf-8",
        newline="")


def load():
    spec = importlib.util.spec_from_file_location("_seed_runner_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def entry(**over):
    base = {
        "id": "ctl-x-one", "requirement": "CTL-1", "owner_step": "S4",
        "module": "tool.py", "state": "live",
        "entry_point": ["python", "{repo}/tool.py"],
        "seed": {"files": {"data.json": "BAD"}, "args": ["{tree}/data.json"],
                 "expect_exit": 1, "expect_code": "refused"},
        "twin": {"files": {"data.json": "GOOD"}, "args": ["{tree}/data.json"],
                 "expect_exit": 0},
        "acceptance_test": "core/tests/test_stub.py::Stub::test_ok",
    }
    base.update(over)
    return base


def registry(entries):
    return json.dumps({"schema": "bvh.controls/1", "controls": entries}, indent=2)


def freeze(rows):
    controls = [row if isinstance(row, dict)
                else {"id": row, "reason": "known inert", "owner": "S4"}
                for row in rows]
    return json.dumps({"schema": "bvh.inert-freeze/1",
                       "frozen_at": "2026-12-22T00:00:00",
                       "controls": controls}, indent=2)


def inventory(ids):
    return json.dumps({"schema": "bvh.control-inventory/1",
                       "controls": [{"id": i, "state": "live"} for i in ids]})


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl1-run-"))
        (self.tmp / "core" / "tests").mkdir(parents=True)
        (self.tmp / "tool.py").write_text(TOOL, encoding="utf-8", newline="")
        (self.tmp / "core" / "tests" / "test_stub.py").write_text(
            STUB, encoding="utf-8", newline="")
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        self.entries = [entry()]
        self.frozen = []
        os.environ.pop(self.mod.ACTIVE_ENV, None)

    def tearDown(self):
        os.environ.pop(self.mod.ACTIVE_ENV, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self):
        write_controls(self.tmp, self.entries)
        (self.tmp / "docs" / "controls" / "inert.json").write_text(
            freeze(self.frozen), encoding="utf-8", newline="")

    def run_all(self, run_at_tests=True):
        self.write()
        return self.mod.run(self.tmp, workdir=str(self.tmp / "work"),
                            run_at_tests=run_at_tests, allow_nested=True)


class CleanRun(Base):
    def test_a_live_control_passes_its_seed_twin_and_acceptance_test(self):
        report = self.run_all()
        self.assertTrue(report.ok(), report.as_dict())
        row = report.results[0]
        self.assertEqual((row.seed, row.twin, row.at_test), ("ok", "ok", "ok"))


class SeedPaths(Base):
    """A root is moved into the seed's own tree, and nowhere else."""

    def test_a_named_root_points_into_the_seed_tree(self):
        code, out, _err, problem = self.mod._run(
            [sys.executable, "-c",
             "import os; print(os.environ['BVH_PATH_SKILLS'])"],
            str(self.tmp), 60, {"skills": "kimi/skills"})
        self.assertEqual((code, problem), (0, None))
        self.assertEqual(Path(out.strip()), self.tmp / "kimi" / "skills")

    def test_a_folder_outside_the_tree_is_refused(self):
        for folder in ("../skills", "C:/skills", "/skills", ""):
            with self.subTest(folder=folder):
                self.entries = [entry()]
                self.entries[0]["seed"]["paths"] = {"skills": folder}
                with self.assertRaises(
                        self.mod.control_registry.RegistryRefused) as seen:
                    self.run_all()
                self.assertEqual(seen.exception.code, "control_registry_shape")


class BrokenSeed(Base):
    def test_a_seed_that_passes_on_its_violation_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(seed={"files": {"data.json": "GOOD"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 1, "expect_code": "refused"},
                              twin={"files": {"data.json": "BAD"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 0})]
        self.frozen = list(FROZEN)
        report = self.run_all()
        self.assertEqual(report.code, "seed_passed_on_violation")
        self.assertIn("ctl-x-one", report.inert())

    def test_a_seed_that_fails_with_another_code_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(seed={"files": {"data.json": "BAD"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 1, "expect_code": "other"})]
        self.assertEqual(self.run_all().code, "expected_code_mismatch")

    def test_a_clean_twin_that_fails_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(twin={"files": {"data.json": "BAD", "note": "twin"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 0})]
        self.assertEqual(self.run_all().code, "clean_twin_failed")


class ShippedEntry(Base):
    def test_a_seed_that_calls_the_gate_function_is_refused(self):
        self.frozen = list(FROZEN)
        self.maxDiff = None
        self.entries = [entry(entry_point=["python", "-c", "from tool import main"],
                              twin={"files": {"data.json": "GOOD2"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 0})]
        try:
            report = self.run_all()
        except self.mod.control_registry.RegistryRefused as exc:
            self.assertEqual(exc.problems[0]["code"], "entry_point_not_shipped")
            return
        self.assertEqual(report.code, "entry_point_not_shipped")

    def test_a_seed_with_its_own_argv_is_refused_before_it_runs(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(seed={"files": {"data.json": "BAD"},
                                    "argv": ["python", "-c", "pass"],
                                    "expect_exit": 1,
                                    "expect_code": "refused"})]
        with self.assertRaises(self.mod.control_registry.RegistryRefused) as ctx:
            self.run_all()
        self.assertEqual(ctx.exception.problems[0]["code"], "seed_argv_not_allowed")

    def test_an_entry_point_under_the_seed_tree_is_refused(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(entry_point=["python", "{tree}/tool.py"],
                              twin={"files": {"data.json": "GOOD2"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 0})]
        try:
            report = self.run_all()
        except self.mod.control_registry.RegistryRefused as exc:
            self.assertEqual(exc.problems[0]["code"], "entry_point_not_shipped")
            return
        self.assertEqual(report.code, "entry_point_not_shipped")


class AcceptanceTest(Base):
    def test_an_acceptance_test_that_fails_is_not_live(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(acceptance_test="core/tests/test_stub.py::Stub::test_red")]
        self.assertEqual(self.run_all().code, "acceptance_test_failed")

    def test_a_skipped_test_is_not_a_pass(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(acceptance_test="core/tests/test_stub.py::Stub::"
                                               "test_skipped")]
        self.assertEqual(self.run_all().code, "acceptance_test_skipped")

    def test_an_expected_failure_is_not_a_pass(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(acceptance_test="core/tests/test_stub.py::Stub::"
                                               "test_xfail")]
        self.assertEqual(self.run_all().code, "acceptance_test_expected_failure")

    def test_zero_tests_collected_is_not_a_pass(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(acceptance_test="core/tests/test_stub.py::Stub::"
                                               "test_absent")]
        self.assertEqual(self.run_all().code, "acceptance_test_failed")


class Traceback(Base):
    def test_a_traceback_is_never_the_expected_failure(self):
        (self.tmp / "tool.py").write_text(TOOL_CRASH, encoding="utf-8", newline="")
        self.frozen = list(FROZEN)
        self.assertEqual(self.run_all().code, "seed_traceback")

    def test_a_seed_without_an_exact_code_is_refused(self):
        self.frozen = list(FROZEN)
        self.entries = [entry(seed={"files": {"data.json": "BAD"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 1})]
        with self.assertRaises(self.mod.control_registry.RegistryRefused) as ctx:
            self.run_all()
        self.assertEqual(ctx.exception.problems[0]["code"], "seed_code_missing")


class FreezeShape(Base):
    def test_a_freeze_of_the_wrong_schema_is_refused_by_name(self):
        freeze = self.tmp / "inert.json"
        freeze.write_text(json.dumps({"schema": "something/else",
                                      "controls": []}), encoding="utf-8")
        with self.assertRaises(self.mod.SeedRefused) as caught:
            self.mod.load_freeze(freeze)
        self.assertEqual(caught.exception.code, "freeze_shape")


class GitInitFails(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def test_a_git_init_that_fails_refuses_the_seed_tree(self):
        import tempfile
        from pathlib import Path
        real = subprocess.run

        class Failed:
            returncode = 128
            stdout = ""
            stderr = "fatal: seeded"

        def refuse(*args, **kwargs):
            return Failed()

        tmp = Path(tempfile.mkdtemp(prefix="bvh-seed-git-"))
        try:
            subprocess.run = refuse
            try:
                with self.assertRaises(self.mod.SeedRefused) as caught:
                    self.mod.build_tree(tmp / "tree", {"git_init": True})
                self.assertEqual(caught.exception.code, "seed_git_init_failed")
            finally:
                subprocess.run = real
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


class Freeze(Base):
    def test_an_inert_control_that_is_not_frozen_is_refused(self):
        self.entries = [entry(seed={"files": {"data.json": "GOOD"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 1, "expect_code": "refused"},
                              twin={"files": {"data.json": "BAD"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 0})]
        report = self.run_all()
        self.assertEqual(report.code, "inert_unfrozen")
        self.assertIn("inert_unfrozen", [row["code"] for row in report.problems])

    def test_a_frozen_control_that_is_live_is_refused(self):
        self.frozen = list(FROZEN)
        report = self.run_all()
        self.assertEqual(report.code, "inert_stale")

    def test_a_deferred_control_is_inert_and_frozen(self):
        self.entries = [entry(state="deferred", defer_reason="owner record pending")]
        self.frozen = list(FROZEN)
        report = self.run_all()
        self.assertTrue(report.ok(), report.as_dict())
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

    def test_a_missing_freeze_is_refused_with_the_counts(self):
        self.write()
        (self.tmp / "docs" / "controls" / "inert.json").unlink()
        with self.assertRaises(self.mod.gate_base.InputRefused) as ctx:
            self.mod.run(self.tmp, workdir=str(self.tmp / "work"),
                         run_at_tests=False)
        self.assertEqual(ctx.exception.counts["failed"], 1)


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
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 1, "expect_code": "refused"},
                              twin={"files": {"data.json": "BAD"},
                                    "args": ["{tree}/data.json"],
                                    "expect_exit": 0})]
        self.write()
        run = subprocess.run(
            [sys.executable, str(MODULE), "--all", "--root", str(self.tmp),
             "--no-at-tests", "--workdir", str(self.tmp / "work")],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"], "seed_passed_on_violation")

    def test_a_name_no_control_has_is_refused_never_an_empty_pass(self):
        self.write()
        run = subprocess.run(
            [sys.executable, str(MODULE), "--only", "no-such-control",
             "--root", str(self.tmp), "--no-at-tests"],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"], "control_unknown")


class Limits(unittest.TestCase):
    """50: the limit is for a hang, not for a start's cost (three pushes)."""

    def test_the_seed_limit_fits_a_launch(self):
        import inspect
        import seed_runner
        self.assertGreaterEqual(seed_runner.SEED_TIMEOUT, 300)
        # every message names the constant, never a literal of its own
        source = inspect.getsource(seed_runner)
        self.assertEqual(source.count("did not finish in {SEED_TIMEOUT}s"), 3)
        self.assertNotIn("120s", source)


if __name__ == "__main__":
    unittest.main()
