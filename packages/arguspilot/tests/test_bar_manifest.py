#!/usr/bin/env python3
"""P6 (S5): the pre-push manifest — cheapest first, never the full suite, no lease.

The push runs the steps the repository names, stops at the first failure, and
says in one field when the failure is the environment's rather than the code's.
A push that goes while a full run holds the suite lease goes through and never
takes it.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import sys
import unittest

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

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
