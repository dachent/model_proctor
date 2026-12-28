#!/usr/bin/env python3
"""TRK-2#0 — the TrackerAdapter contract on Jira, through a REST v3 double.

The suite had only ever run on the fakes and on scene transports that answer what
this adapter expects. Here it runs on `jira_double.JiraTransport`: the seam
`JiraTrackerAdapter(transport=...)` takes, answering **Atlassian REST v3** —
each endpoint, its payload, its status codes and its paging as the documentation
states them (cited in that file). The suite is run in `implemented` mode with
every seed the suite requires present, so no check can vanish through a skip.

What the Jira refusals should become, in the adapter's own words:

  * a 404 issue read (or a links list that is not there) -> `ADAPTER_UNKNOWN`,
    "unknown" and never an empty answer;
  * a transition Jira does not offer, an unknown or unwritable field -> a typed
    refusal, never a silent no-op;
  * a 409 stale write -> a refusal naming the conflict;
  * a 429 -> a refusal, not a crash.

A node that fails here is a finding on `packages/arguspilot/jira_adapter.py`
(the adapter misread what Jira sends), not on this double.
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import _support  # noqa: E402

_support.import_package()
sys.path.insert(0, str(_HERE.parents[2] / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import jira_double  # noqa: E402
import selftest_gate  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(self._restore, saved)

    @staticmethod
    def _restore(saved):
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved

    def transport(self, **over):
        world = jira_double.suite_world()
        world.update(over)
        return jira_double.JiraTransport(world)

    def adapter(self, **over):
        return jira_adapter.JiraTrackerAdapter(transport=self.transport(**over))


class Contract(Base):
    def test_the_suite_is_green_on_jira_with_every_seed_present(self):
        """The whole frozen suite, implemented mode, no seed missing."""
        adapter = self.adapter()
        seeds = contract_suite.seed_values(adapter)
        missing = [name for name in
                   contract_suite.SEED_REQUIRED["TrackerAdapter"]
                   if seeds.get(name) in (None, "", [], {})]
        self.assertEqual(missing, [], "a seed the suite reads is absent")
        # a fresh adapter per scenario, as the suite asks (`factory`)
        contract_suite.check_interface(
            self, "TrackerAdapter", factory=self.adapter,
            expect="implemented")

    def test_a_404_issue_is_unknown_and_never_an_empty_ticket(self):
        adapter = self.adapter()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            adapter.read_ticket("PROJ-404")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                         caught.exception)

    def test_a_transition_jira_does_not_offer_is_refused(self):
        adapter = self.adapter()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            adapter.transition("PROJ-5", "REVIEW", "jira:comment:1", "bvh:r1")
        self.assertIn(caught.exception.code,
                      (ifc.ADAPTER_REFUSED, ifc.ILLEGAL_TRANSITION),
                      caught.exception)

    def test_an_unknown_or_unwritable_field_is_refused(self):
        adapter = self.adapter()
        for field in ("no-such-field", "readonly"):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                adapter.set_field("PROJ-1", field, "v", "0" * 64, "bvh:f-%s"
                                  % field)
            self.assertTrue(caught.exception.code, caught.exception)

    def test_a_429_is_a_refusal_not_a_crash(self):
        adapter = self.adapter(rate_limited=1)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            adapter.read_comments("PROJ-1")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                         caught.exception)


if __name__ == "__main__":
    unittest.main()
