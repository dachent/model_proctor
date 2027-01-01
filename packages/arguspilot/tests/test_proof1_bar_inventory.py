#!/usr/bin/env python3
"""MRG-2#1 (R9): the required jobs are derived from `ci.yml`, not from the
pre-push file.

The audit (recut rc-1) found the ci.yml-derived job ids droppable with the named
test green: its missing job lived in pinned-check.yml, the file the cut still
reads. Two nodes here:

* the inventory the prepush verb parses: the jobs of a workflow file the JSON
  never lists are that file's own ids;
* the bar's required-job rule over that inventory: a green run that does not
  name every job `ci.yml` states is refused by that job's name -- with the ids
  dropped the same run passes.

Red when a manifest's job list is only what the pre-push file says.
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import bar_paths  # noqa: E402

if str(bar_paths.PKG) not in sys.path:
    sys.path.insert(0, str(bar_paths.PKG))
if str(bar_paths.REPO / "core") not in sys.path:
    sys.path.insert(0, str(bar_paths.REPO / "core"))
if str(bar_paths.BAR) not in sys.path:
    sys.path.insert(0, str(bar_paths.BAR))

import interfaces as ifc  # noqa: E402
import manifest as manifest_module  # noqa: E402

#: The repository's own workflow files: `ci.yml` states these two jobs, the
#: pinned check its own. The inventory below reads them, so the bar's required
#: list is the repository's, never a fixture's idea of it.
CI_JOBS = ("suites", "smoke")
PINNED_JOBS = ("pinned",)
PIPELINE = ("docs/ab/manifest.json", ".bvh/prepush.json",
            ".github/workflows/ci.yml", ".github/workflows/pinned-check.yml")
HEAD = "a" * 40


def tree_bytes(*rel):
    return (bar_paths.REPO / Path(*rel)).read_bytes()


def inventory_of_the_tree():
    """The inventory `bar/cli.py prepush` parses, over the repository's files."""
    bodies = {path: tree_bytes(path).decode("utf-8")
              for path in PIPELINE if path.startswith(".github/")}
    return manifest_module.load(
        tree_bytes("docs/ab/manifest.json").decode("utf-8"),
        tree_bytes(".bvh/prepush.json").decode("utf-8"),
        source="the tree", workflow_bodies=bodies)


class Derived(unittest.TestCase):
    """The inventory `prepush` parses: the workflow file's own job ids."""

    def test_every_job_the_workflow_states_is_in_the_inventory(self):
        """Red: a workflow file names no job as far as the inventory knows."""
        one = inventory_of_the_tree()
        stated = {workflow.name: tuple(workflow.jobs) for workflow in one.workflows}
        self.assertEqual(stated.get("CI"), CI_JOBS, one.as_dict()["workflows"])
        self.assertEqual(stated.get("Pinned check"), PINNED_JOBS,
                         one.as_dict()["workflows"])
        self.assertEqual(sorted(job.name for job in one.jobs
                                if job.workflow == "CI"), sorted(CI_JOBS),
                         one.as_dict()["jobs"])
        self.assertEqual(set(one.names()), set(CI_JOBS + PINNED_JOBS),
                         one.as_dict()["jobs"])
        self.assertEqual(one.uncovered(), (),
                         "a workflow the pre-push file stands for has a step")


class Required(unittest.TestCase):
    """The bar's required checks, over the inventory the files give."""

    def read(self, jobs):
        import test_bar_evaluator as fixture
        run = ifc.RunView("run-1", HEAD, "success", jobs=tuple(jobs),
                          started_at="2026-12-24T10:00:00Z")
        return fixture.green(inventory=inventory_of_the_tree(), run=run)

    def test_a_run_that_misses_a_job_ci_yml_states_is_refused_by_its_name(self):
        """Red: `smoke` is in ci.yml, the run does not name it, the bar approves."""
        import bar_evaluator
        read, cfg = self.read(("suites:success", "pinned:success"))
        one = bar_evaluator.evaluate(read, cfg)
        self.assertFalse(one.approved, one.text())
        self.assertIn("job_missing", one.codes, one.as_dict())
        named = [reason.subject for reason in one.reasons
                 if reason.code == "job_missing"]
        self.assertIn("smoke", named, one.as_dict())

    def test_a_run_that_names_every_job_is_approved(self):
        """The twin: the same read, every job named, and the bar approves."""
        import bar_evaluator
        read, cfg = self.read(("suites:success", "smoke:success",
                               "pinned:success"))
        one = bar_evaluator.evaluate(read, cfg)
        self.assertTrue(one.approved, one.text())


if __name__ == "__main__":
    unittest.main()
