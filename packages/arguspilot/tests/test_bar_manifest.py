#!/usr/bin/env python3
"""P6 (S5): the pre-push manifest — cheapest first, never the full suite, no lease.

The push runs the steps the repository names, stops at the first failure, and
says in one field when the failure is the environment's rather than the code's.
A push that goes while a full run holds the suite lease goes through and never
takes it.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import os
import sys
import unittest


#: The `BVH_PATH_STATE` this file found, so a test's state never leaks into the
#: next file: a helper sets the environment to its own temp state, and n49 shows
#: what a leak costs (a later file's doctor reads a state nobody named).
_STATE_AT_IMPORT = os.environ.get("BVH_PATH_STATE")


def tearDownModule():
    """Put `BVH_PATH_STATE` back after this file's tests."""
    if _STATE_AT_IMPORT is None:
        os.environ.pop("BVH_PATH_STATE", None)
    else:
        os.environ["BVH_PATH_STATE"] = _STATE_AT_IMPORT
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import hooks_check  # noqa: E402
import inventory  # noqa: E402
import manifest  # noqa: E402
import suite  # noqa: E402
import refusal  # noqa: E402

MANIFEST = json.dumps({"schema": inventory.MANIFEST_SCHEMA,
                       "workflows": ["CI", "Pinned check"]})
WF = {"CI": [".github/workflows/ci.yml"],
      "Pinned check": [".github/workflows/pinned-check.yml"]}


def prepush(entries=None, python="3.10"):
    entries = entries if entries is not None else [
        {"job": "CI", "name": "registry", "cost_s": 8,
         "command": ["python", "core/control_registry.py", "--check"]},
        {"job": "CI", "name": "scope", "cost_s": 2,
         "command": ["bash", "scripts/scope_gate.sh"]},
        {"job": "Pinned check", "name": "freeze", "cost_s": 3,
         "command": ["python", "core/interface_freeze.py", "--check"]}]
    return json.dumps({"schema": inventory.SCHEMA, "python": python,
                       "workflows": WF, "jobs": entries})


def bodies():
    return {WF["CI"][0]: suite.workflow_text("CI", ("suites",)),
            WF["Pinned check"][0]: suite.workflow_text("Pinned check",
                                                       ("pinned",))}


def stock(**over):
    one = inventory.parse(MANIFEST, prepush(), source="base",
                          workflow_bodies=bodies())
    for key, value in over.items():
        one = one._replace(**{key: value})
    return one


class Runner:
    """A runner that answers per step and remembers the order it was asked."""

    def __init__(self, exits=None):
        self.exits = dict(exits or {})
        self.order = []

    def __call__(self, step, cwd, timeout_s):
        self.order.append(step.name)
        return self.exits.get(step.name, 0), "the log of %s" % step.name


class Steps(unittest.TestCase):
    def test_the_cheapest_step_runs_first_and_all_of_them_pass(self):
        runner = Runner()
        one = manifest.run(stock(), runner=runner)
        self.assertTrue(one.ok, one.as_dict())
        self.assertEqual(runner.order, ["scope", "freeze", "registry"])

    def test_the_first_failure_stops_the_run_and_keeps_its_log(self):
        runner = Runner({"freeze": 2})
        one = manifest.run(stock(), runner=runner)
        self.assertFalse(one.ok)
        self.assertEqual(one.failed, "freeze")
        self.assertEqual(runner.order, ["scope", "freeze"])
        self.assertIn("the log of freeze", one.log)

    def test_the_full_suite_is_never_run(self):
        # A job with no step in the pre-push file is not a step a push runs.
        runner = Runner()
        one = manifest.run(stock(), runner=runner)
        self.assertNotIn("CI", runner.order)
        self.assertTrue(all(entry["job"] in ("CI", "Pinned check")
                            for entry in one.ran))

    def test_a_push_during_a_full_run_goes_through_and_takes_no_lease(self):
        taken = []

        class Lease:
            def held(self):
                return True

            def acquire(self, *args, **kwargs):
                taken.append(args)
                raise AssertionError("a push never takes the suite lease")

        one = manifest.run(stock(), runner=Runner(), held=Lease().held)
        self.assertTrue(one.ok)
        self.assertTrue(one.lease_held)
        self.assertEqual(taken, [])


class Environment(unittest.TestCase):
    def test_another_python_is_an_environment_failure_and_no_code_finding(self):
        one = manifest.run(stock(), runner=Runner(), )
        self.assertTrue(one.ok)
        import sys as real_sys
        running = "%d.%d" % real_sys.version_info[:2]
        mismatch = stock(python="3.99")
        answer = manifest.run(mismatch, runner=Runner())
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes, ["environment_failure"])
        self.assertIn("python", answer.environment)
        self.assertEqual(answer.ran, ())

    def test_a_manifest_with_no_step_refuses_a_push(self):
        one = stock(steps=())
        answer = manifest.run(one, runner=Runner())
        self.assertFalse(answer.ok)
        self.assertIn("manifest_missing", answer.codes)

    def test_a_missing_inventory_is_a_refusal_not_a_clean_push(self):
        answer = manifest.run(None, runner=Runner())
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes, ["inventory_missing"])

    def test_the_facts_a_seed_states_are_the_steps_and_the_python(self):
        facts = manifest.applied(stock())
        self.assertEqual(facts["python"], "3.10")
        self.assertEqual([one["name"] for one in facts["steps"]],
                         ["scope", "freeze", "registry"])
        json.dumps(facts)


class Hooks(unittest.TestCase):
    """CTL-4 before a push: the hook the file names, or a refusal with its code."""

    #: The harness's own hook, byte for byte (43): `hook_is_shipped` compares its
    #: digest, and `GATE_HOOK_SH` is a copy that has drifted from the file.
    HONEST = (REPO_ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8")

    def repo(self, folder, hooks_path=None, hook=False, text=None, commit=False):
        import subprocess
        subprocess.run(["git", "init", "-q", str(folder)], check=True,
                       capture_output=True, timeout=120)
        subprocess.run(["git", "config", "bvh.harness", str(REPO_ROOT)],
                       cwd=str(folder), check=True, capture_output=True,
                       timeout=120)

        def git(*argv):
            subprocess.run(["git", *argv], cwd=str(folder), check=True,
                           capture_output=True, timeout=120)
        if commit:
            (Path(folder) / "README.md").write_text("a fixture\n",
                                                    encoding="utf-8")
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "add", "README.md")
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-qm", "the base")
        if hooks_path is not None:
            git("config", "core.hooksPath", hooks_path)
        if hook:
            target = Path(folder) / hooks_path / "pre-push" \
                if hooks_path else Path(folder) / ".git" / "hooks" / "pre-push"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text or self.HONEST, encoding="utf-8",
                              newline="")
        return folder

    def asked(self):
        body = json.loads(prepush())
        body["hooks"] = {"hook": "pre-push"}
        one = inventory.parse(MANIFEST, json.dumps(body), source="base",
                              workflow_bodies=bodies())
        self.assertEqual(one.hooks, {"hook": "pre-push"})
        return one

    def test_an_unset_hooks_path_stops_the_push_before_a_step(self):
        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory(prefix="prepush-hooks-") as tmp:
            tree = self.repo(P(tmp) / "tree")
            runner = Runner()
            answer = manifest.run(self.asked(), runner=runner, cwd=str(tree))
            self.assertFalse(answer.ok)
            self.assertEqual(answer.codes, ["hooks_refused"])
            self.assertIn("hooks_path_unset", answer.problems[0].detail)
            self.assertEqual(answer.ran, (), "a step ran before the hook was read")
            self.assertEqual(runner.order, [])

            # the clean twin: a hooks path, the hook on disk and the probe
            # record made on exactly that folder — the push goes on
            import hooks_check
            state = P(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            tree = self.repo(P(tmp) / "twin", hooks_path=".git/hooks",
                             hook=True, commit=True)
            body = hooks_check.record(str(tree))
            self.assertIsNone(body["code"], body)
            twin = manifest.run(self.asked(), runner=Runner(), cwd=str(tree))
            self.assertTrue(twin.ok, twin.as_dict())

    def test_a_hook_nobody_has_shown_refusing_stops_the_push(self):
        """The pair to the twin: the shipped hook with no passing record is
        stopped, and a record made on it lets the push go on."""
        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory(prefix="prepush-unproven-") as tmp:
            import hooks_check
            state = P(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            tree = self.repo(P(tmp) / "tree", hooks_path=".git/hooks",
                             hook=True, commit=True)
            answer = manifest.run(self.asked(), runner=Runner(), cwd=str(tree))
            self.assertFalse(answer.ok, answer.as_dict())
            self.assertEqual(answer.codes, ["hooks_refused"])
            self.assertIn("was never shown refusing", answer.problems[0].detail)
            self.assertIn("--record", answer.problems[0].detail)
            body = hooks_check.record(str(tree))
            self.assertIsNone(body["code"], body)
            again = manifest.run(self.asked(), runner=Runner(), cwd=str(tree))
            self.assertTrue(again.ok, again.as_dict())

    def test_a_delegating_hook_with_a_working_helper_is_not_the_hook(self):
        """43 (red first): the push check read the record only, so a delegating
        hook with a working helper and a standing record passed."""
        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory(prefix="prepush-delegating-") as tmp:
            import hooks_check
            state = P(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            hook = ("#!/bin/sh\nHARNESS=$(git config --get bvh.harness)\n"
                    "exec python \"$HARNESS/core/hooks_check.py\" --pre-push "
                    "--remote \"${1:-}\" --url \"${2:-}\" --repo .\n")
            tree = self.repo(P(tmp) / "tree", hooks_path=".git/hooks",
                             hook=True, commit=True, text=hook)
            body = hooks_check.record(str(tree))
            self.assertIsNone(body["code"], body)          # a standing record
            answer = manifest.run(self.asked(), runner=Runner(), cwd=str(tree))
            self.assertFalse(answer.ok, answer.as_dict())
            self.assertEqual(answer.codes, ["hooks_refused"])
            self.assertIn("hook_not_shipped", answer.problems[0].detail)

    def test_a_file_that_does_not_ask_checks_no_hook(self):
        body = json.loads(prepush())
        body.pop("hooks", None)
        one = inventory.parse(MANIFEST, json.dumps(body), source="base",
                              workflow_bodies=bodies())
        self.assertIsNone(one.hooks)

    def test_a_hooks_entry_of_the_wrong_shape_is_the_file_s_refusal(self):
        for wrong in ({"hook": ""}, {"hook": 3}, ["pre-push"], {"other": 1}):
            body = json.loads(prepush())
            body["hooks"] = wrong
            one = inventory.parse(MANIFEST, json.dumps(body), source="base",
                                  workflow_bodies=bodies())
            self.assertTrue(one.problems, wrong)
            self.assertEqual(one.hooks, None, wrong)


class Shipped(unittest.TestCase):
    def test_the_repository_s_own_prepush_file_parses(self):
        body = (REPO_ROOT / inventory.PREPUSH_PATH).read_text(encoding="utf-8")
        files = {"CI": ".github/workflows/ci.yml",
                 "Pinned check": ".github/workflows/pinned-check.yml"}
        one = inventory.parse((REPO_ROOT / inventory.PATH).read_text(
            encoding="utf-8"), body, source="the tree",
            workflow_bodies={path: (REPO_ROOT / path).read_text(encoding="utf-8")
                             for paths in files.values() for path in [paths]})
        self.assertEqual(one.problems, (), [r.detail for r in one.problems])
        self.assertEqual(one.python, "3.10")
        self.assertTrue(one.steps)
        for step in one.steps:
            self.assertIsNotNone(one.workflow(step.job),
                                 "%s stands for no workflow" % step.name)
            self.assertTrue(step.command)


if __name__ == "__main__":
    unittest.main()
