#!/usr/bin/env python3
"""TRK-2#1: the frozen conformance suite green on Jira and on the fake.

TRK-2 (plan row TRK-2): "one shared conformance suite run against every adapter
and a test-only fake". This node runs the frozen TrackerAdapter suite over the
shipped Jira adapter on its transport double and counts what ran: every scenario
of the frozen list ran (none omitted, none skipped), each got a fresh adapter,
and every one passed. The fake's leg is the same frozen suite over the strict
test-only fake, with no skipped call.

The CodeHost half over Bitbucket is not green: `revoke_approval` fails on every
real-transport double, which the product-gap note names.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_adapters.py" -v
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG, _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402

SITE = "https://acme.atlassian.net"


def _runner():
    class Runner(unittest.TestCase):
        def runTest(self):
            pass
    return Runner()


class Jira(unittest.TestCase):
    def setUp(self):
        import selftest_gate
        import jira_adapter
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)

    def adapter(self):
        import jira_adapter
        import jira_double
        double = jira_double.JiraHttpDouble(jira_double.suite_world(),
                                            site="acme.atlassian.net")
        seeds = jira_double.suite_world()["seed"]
        return jira_adapter.JiraTrackerAdapter(
            transport=double, site=SITE, account="harness-bot@example.invalid",
            credential=lambda: "token", project="PROJ", owner="agent",
            owner_account="agent", seed=seeds)

    def test_every_frozen_tracker_scenario_runs_and_passes_on_jira(self):
        scenarios = [one for one in contract_suite.SCENARIOS
                     if one.interface == "TrackerAdapter"]
        self.assertTrue(scenarios, "the frozen suite names no tracker scenario")
        failures, skips, ran = [], [], []
        for scenario in scenarios:
            fresh = contract_suite._fresh(None, self.adapter, "TrackerAdapter")
            try:
                contract_suite._require_seeds(fresh, "TrackerAdapter")
                scenario.run(fresh)
                ran.append(scenario.name)
            except contract_suite.ContractError as exc:
                failures.append("%s: %s" % (scenario.name, exc))
            except contract_suite.SkipCall as exc:
                skips.append("%s: %s" % (scenario.name, exc))
        self.assertEqual(skips, [], "a seed is missing on the Jira double")
        self.assertEqual(failures, [], "the suite failed on the Jira adapter")
        self.assertEqual(sorted(ran), sorted(one.name for one in scenarios),
                         "a scenario of the frozen suite did not run on Jira")


class Fake(unittest.TestCase):
    def test_the_frozen_suite_is_green_on_the_strict_fake_with_no_skipped_call(self):
        import adapter_doubles
        holder = [_runner()]
        results = []
        for interface, impl in (("TrackerAdapter", adapter_doubles.StrictTracker),
                                ("CodeHost", adapter_doubles.StrictCodeHost)):
            inner = holder[0]

            class Inside(unittest.TestCase):
                def test_the_suite(self):
                    contract_suite.check_interface(self, interface,
                                                   impl=impl(),
                                                   expect="implemented",
                                                   factory=impl)
            case = Inside("test_the_suite")
            result = unittest.TestResult()
            case.run(result)
            results.append((interface, result))
        for interface, result in results:
            self.assertEqual((result.failures, result.errors), ([], []),
                             "%s failed on the strict fake" % interface)
            self.assertEqual(result.skipped, [],
                             "%s skipped a call on the strict fake" % interface)


if __name__ == "__main__":
    unittest.main()
