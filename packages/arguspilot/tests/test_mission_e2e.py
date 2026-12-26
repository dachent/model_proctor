#!/usr/bin/env python3
"""The three-ticket fixture mission, run once on the test-only world (S-E2Ea, b/c).

The mission's data is `tests/fixtures/mission/`; the runner is
`tests/mission_runner.py`. This test runs the mission end to end — the shipped
governor as a process of its own, the durable tracker, the durable code host and
the host server — and reads every state from what those processes wrote.

A state whose shipped caller does not exist yet is red with its `owed_by`; the
test asserts the exact code and the step that owes it, so the red is recorded,
never hidden and never skipped. The three seeded faults are asserted separately:
each is red for its own reason.

These are the step's one end-to-end CI unit, not a unit test: the run starts
several processes and kills one of them, so it takes minutes, not seconds.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_mission_e2e.py" -v
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import mission_runner  # noqa: E402

#: The states that are red until WIRE-A lands, with the code each must show.
OWED_TODAY = {"preflight-dispatch": "governor_did_not_read_settings",
              "plan-gate-dispatch": "session_started_for_unpublished_plan",
              "blocked-dispatch": "session_started_for_blocked",
              "page-settle": "page_intent_not_settled"}
#: The states that must be green on this head.
GREEN_TODAY = ("onboard", "settings-preflight", "plan-publish",
               "blocked-readiness", "kill-page", "kill-spool", "closure-done",
               "renderers", "bar-repair")
VARIANTS = {"blocked-dispatched": ("blocked-dispatch",
                                   "session_started_for_blocked"),
            "duplicate-write": ("kill-page", "duplicate_page"),
            "unpublished-plan": ("plan-gate-dispatch",
                                 "session_started_for_unpublished_plan")}


class TheMission(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mission-run-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_mission_runs_end_to_end(self):
        report = mission_runner.run(out=self.tmp / "clean")
        by_id = {one["id"]: one for one in report["states"]}
        self.assertEqual(sorted(by_id), sorted(list(GREEN_TODAY) + list(OWED_TODAY)),
                         by_id.keys())
        for name in GREEN_TODAY:
            self.assertTrue(by_id[name]["ok"], (name, by_id[name]["reading"]))
        for name, code in OWED_TODAY.items():
            entry = by_id[name]
            self.assertFalse(entry["ok"], name)
            self.assertEqual(entry["code"], code, (name, entry["reading"]))
            self.assertEqual(entry["owed_by"], "WIRE-A", name)
        self.assertTrue(report["ok"], report["red"])

    def test_each_seeded_fault_is_red_for_its_own_reason(self):
        for fault, (state, code) in VARIANTS.items():
            with self.subTest(fault=fault):
                report = mission_runner.run(out=self.tmp / fault, fault=fault,
                                            only=[state])
                entry = {one["id"]: one for one in report["states"]}[state]
                self.assertTrue(entry["red"], (fault, entry["reading"]))
                self.assertEqual(entry["code"], code, (fault, entry["reading"]))


if __name__ == "__main__":
    unittest.main()
