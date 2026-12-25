#!/usr/bin/env python3
"""P7 (S5): the refusal-test suite through the shipped CLI, and COU-4's import scan.

The suite is run as the lead runs it: one command, a seed and a count as
arguments, no injected stand-in. What is held: every refused case has its own
reason; the red case's twin — the same PR with the build alone changed — is
approved, so a bar that refuses everything fails; the reasons are recorded apart
from the host's answer; and no council row or module is anywhere on the path.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import suite  # noqa: E402

COUNCIL = {"council_verify", "council_classify", "council_packet",
           "convene_council", "disproof_verify"}

CLI = PKG / "bar" / "cli.py"


def run_cli(*args, timeout=300):
    with tempfile.TemporaryDirectory(prefix="bvh-s5-cli-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(CLI), *args],
                              cwd=scratch, capture_output=True, text=True,
                              timeout=timeout, env=env)


class Suite(unittest.TestCase):
    def test_every_refused_case_has_its_own_reason(self):
        one = suite.run_suite()
        self.assertTrue(one["ok"], [case for case in one["cases"]
                                    if not case["ok"]])
        codes = [case["codes"][0] for case in one["cases"] if case["codes"]]
        self.assertEqual(len(codes), len(set(codes)),
                         "two cases share a reason: %s" % codes)

    def test_the_red_pr_and_its_twin(self):
        one = suite.run_suite()
        twins = [one_ for one_ in one["twins"]]
        self.assertEqual(len(twins), 2)
        for twin in twins:
            self.assertTrue(twin["approved"], twin)
            self.assertEqual(twin["codes"], [])

    def test_the_twin_differs_in_the_build_only(self):
        for one in suite.twin_diff():
            self.assertTrue(one["differs_in_the_build_only"], one)

    def test_a_bar_that_refuses_everything_fails(self):
        import evaluator

        original = evaluator.evaluate

        def refuse_always(read, cfg=None):
            return evaluator.Verdict(False, (__import__("refusal").make(
                "approval_refused", "a bar that refuses everything"),), "unknown")

        suite.evaluator.evaluate = refuse_always
        try:
            one = suite.run_suite()
        finally:
            suite.evaluator.evaluate = original
        self.assertFalse(one["ok"], "an all-refusing bar passed the suite")

    def test_a_bar_that_approves_everything_fails(self):
        import evaluator

        original = evaluator.evaluate

        def approve_always(read, cfg=None):
            return evaluator.Verdict(True, (), "governor_required")

        suite.evaluator.evaluate = approve_always
        try:
            one = suite.run_suite()
        finally:
            suite.evaluator.evaluate = original
        self.assertFalse(one["ok"], "an all-approving bar passed the suite")

    def test_the_reasons_are_recorded_apart_from_the_host_answer(self):
        one = suite.run_case([case for case in suite.CASES()
                              if case.expect][0])
        self.assertTrue(one["codes"])
        self.assertIn("host", one)
        self.assertNotIn(one["codes"][0], one["host"]["approvals"])


class Cli(unittest.TestCase):
    def test_the_suite_verb_takes_a_seed_and_a_count(self):
        done = run_cli("suite", "--seed", "2026", "--count", "20")
        self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
        document = json.loads(done.stdout)
        self.assertTrue(document["ok"])
        self.assertEqual(document["random"]["count"], 20)
        self.assertTrue(document["random"]["ok"])

    def test_a_scene_is_checked_through_the_cli_and_its_code_printed(self):
        with tempfile.TemporaryDirectory(prefix="bvh-s5-scene-") as scratch:
            path = Path(scratch) / "scene.json"
            scene = dict(suite.clean(
                name="a scene from a file",
                run={"jobs": ["suites:success"], "status": "success",
                     "started_at": "2026-12-24T10:00:00Z"}))
            path.write_text(json.dumps(scene), encoding="utf-8")
            done = run_cli("check", "--scene", str(path))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "job_missing")

    def test_an_unreadable_scene_is_a_refusal_of_its_input(self):
        done = run_cli("check", "--scene", "no-such-file.json")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "argument_missing")

    def test_each_module_s_own_entry_point_runs_as_it_ships(self):
        with tempfile.TemporaryDirectory(prefix="bvh-s5-entry-") as scratch:
            tree = Path(scratch)
            scene = tree / "scene.json"
            scene.write_text(json.dumps(suite.clean(
                name="a scene for the module's own entry",
                run={"jobs": ["suites:success"], "status": "success",
                     "started_at": "2026-12-24T10:00:00Z"})), encoding="utf-8")
            evaluator = subprocess.run(
                [sys.executable, "packages/arguspilot/bar/evaluator.py",
                 "check", "--scene", "scene.json"],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=300)
            # a relative scene path, resolved against the module's own working
            # directory: the shipped invocation, not a stand-in
            self.assertIn(evaluator.returncode, (1, 2))
            absolute = subprocess.run(
                [sys.executable, str(PKG / "bar" / "evaluator.py"), "check",
                 "--scene", str(scene)], cwd=scratch, capture_output=True,
                text=True, timeout=300)
            self.assertEqual(absolute.returncode, 1,
                             absolute.stdout + absolute.stderr)
            self.assertEqual(json.loads(absolute.stdout)["code"], "job_missing")
            settings = tree / "settings.json"
            settings.write_text(json.dumps({"refs": {"main": [
                ["required_checks", "present", "required: 2"]]},
                "expected": {"main": {"required_checks": "present"}}}),
                encoding="utf-8")
            drifted = subprocess.run(
                [sys.executable, str(PKG / "bar" / "drift.py"), "drift",
                 "--settings", str(settings)], cwd=scratch, capture_output=True,
                text=True, timeout=300)
            self.assertEqual(drifted.returncode, 0,
                             drifted.stdout + drifted.stderr)

    def test_a_wrong_shaped_scene_is_one_typed_refusal(self):
        with tempfile.TemporaryDirectory(prefix="bvh-s5-shape-") as scratch:
            path = Path(scratch) / "scene.json"
            path.write_text('["not", "an", "object"]', encoding="utf-8")
            done = run_cli("check", "--scene", str(path))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "request_invalid")

    def test_the_merge_verb_refuses_main_and_passes_a_step_base(self):
        main = run_cli("merge", "--base", "main")
        self.assertEqual(main.returncode, 1)
        self.assertEqual(json.loads(main.stdout)["code"], "merge_main_refused")
        step = run_cli("merge", "--base", "integration/s2")
        self.assertEqual(step.returncode, 0, step.stdout + step.stderr)


class Council(unittest.TestCase):
    def test_no_bar_module_imports_a_council_or_disproof_module(self):
        done = run_cli("council")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["found"], [])

    def test_the_scan_does_see_a_council_import_when_it_is_there(self):
        with tempfile.TemporaryDirectory(prefix="bvh-s5-council-") as scratch:
            Path(scratch, "bad.py").write_text("import council_verify\n",
                                               encoding="utf-8")
            done = run_cli("council", "--root", scratch)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "council_read")

    def test_no_bar_module_imports_a_council_row_reader(self):
        import ast
        offenders = []
        for path in sorted((PKG / "bar").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [one.name.split(".")[0] for one in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [(node.module or "").split(".")[0]]
                else:
                    continue
                for name in names:
                    if name in COUNCIL:
                        offenders.append("%s: %s" % (path.name, name))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
