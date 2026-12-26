#!/usr/bin/env python3
"""The three-ticket fixture mission, run once on the test-only world (S-E2Ea, b/c).

The mission's data is `tests/fixtures/mission/`; the runner is
`tests/mission_runner.py`. This test runs the mission end to end — the shipped
governor as a process of its own, the durable tracker, the recorded platform
(double) behind the bar's real hosts, the host server — and reads every state
from what those processes wrote.

The guards are wired now (WIRE-A/WIRE-E), so every state must be green and no
state is owed. A seeded fault must therefore **switch off or falsify the guard
it is meant to show**: the link a board reads, the approval a plan gate trusts,
or the occurrence number a page's key is minted from. With the guard the state
is green; with the fault it is red for its own code.

The whole mission runs twice, each from an empty folder, once per host variant.

These are the step's one end-to-end CI unit, not a unit test: the run starts
several processes and kills one of them, so it takes minutes, not seconds.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_mission_e2e.py" -v
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import mission_runner  # noqa: E402

#: Every state must be green: the guards are wired and nothing is owed.
GREEN_TODAY = ("onboard", "settings-preflight", "preflight-dispatch",
               "plan-gate-dispatch", "plan-publish", "blocked-readiness",
               "blocked-dispatch", "kill-page", "page-settle", "kill-spool",
               "closure-done", "turn-question", "renderers", "bar-repair")
VARIANTS = {"blocked-dispatched": ("blocked-dispatch",
                                   "session_started_for_blocked"),
            "duplicate-write": ("kill-page", "duplicate_page"),
            "unpublished-plan": ("plan-gate-dispatch",
                                 "session_started_for_unpublished_plan")}
HOSTS = ("github", "bitbucket")


class TheMission(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mission-run-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_mission_runs_end_to_end_on_both_hosts_twice(self):
        """Twice from an empty folder, per host variant."""
        for host in HOSTS:
            for attempt in (1, 2):
                with self.subTest(host=host, attempt=attempt):
                    report = self.run_once(host, self.tmp / (
                        "clean-%s-%d" % (host, attempt)))
                    by_id = {one["id"]: one for one in report["states"]}
                    self.assertEqual(sorted(by_id), sorted(GREEN_TODAY),
                                     by_id.keys())
                    for name in GREEN_TODAY:
                        entry = by_id[name]
                        self.assertTrue(entry["ok"],
                                        (host, attempt, name,
                                         entry["reading"]))
                        self.assertIsNone(entry["owed_by"],
                                          (host, attempt, name))
                    self.assertTrue(report["ok"], report["red"])

    def run_once(self, host, out):
        """One mission run from an empty folder."""
        out.mkdir(parents=True, exist_ok=True)
        return mission_runner.run(out=out, host_variant=host)

    def test_an_empty_profile_refuses_every_dispatch(self):
        """An empty USERPROFILE: the seat preflight refuses, and nothing starts.

        The governor's own reading: the host-capability lock records the host
        instance and the plugin manifest by name, and with no profile neither
        can be read, so each target is one typed refusal (`check_refused`) and
        no session, lease or start intent is made. That is the reading, not a
        workaround: the states that need a started lane cannot be green here,
        and the blocked ticket is quiet for the same reason.
        """
        out = self.tmp / "empty-profile"
        out.mkdir(parents=True, exist_ok=True)
        saved = os.environ.get("USERPROFILE")
        try:
            os.environ["USERPROFILE"] = ""
            report = mission_runner.run(
                out=out, host_variant="github",
                only=["plan-gate-dispatch", "blocked-dispatch"])
        finally:
            if saved is None:
                os.environ.pop("USERPROFILE", None)
            else:
                os.environ["USERPROFILE"] = saved
        by_id = {one["id"]: one for one in report["states"]}
        gate = by_id["plan-gate-dispatch"]
        self.assertFalse(gate["ok"], gate["reading"])
        self.assertEqual(gate["reading"].get("dispatch_state"), "refused",
                         gate["reading"])
        self.assertEqual(gate["reading"].get("lanes"), [], gate["reading"])
        self.assertEqual(gate["reading"].get("started"), {}, gate["reading"])
        refused = gate["reading"].get("refused") or []
        self.assertTrue(refused, gate["reading"])
        self.assertTrue(all(one.get("code") == "check_refused"
                            for one in refused), refused)
        self.assertIn("no readable host instance", str(refused))
        # the blocked ticket is quiet for the same reason: nothing started
        self.assertTrue(by_id["blocked-dispatch"]["ok"],
                        by_id["blocked-dispatch"]["reading"])

    def test_each_seeded_fault_is_red_for_its_own_reason(self):
        for fault, (state, code) in VARIANTS.items():
            with self.subTest(fault=fault):
                out = self.tmp / fault
                out.mkdir(parents=True, exist_ok=True)
                report = mission_runner.run(out=out, fault=fault, only=[state])
                entry = {one["id"]: one for one in report["states"]}[state]
                self.assertTrue(entry["red"], (fault, entry["reading"]))
                self.assertEqual(entry["code"], code, (fault, entry["reading"]))


if __name__ == "__main__":
    unittest.main()
