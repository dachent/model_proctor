#!/usr/bin/env python3
"""S5 B2: the bar's seam in the governor's own tick, on the fakes.

A governor's config names a `bar` block; the tick calls `gov.hook("bar")` and the
report carries the bar's answer. The *approval* evidence lives in
`test_gov_bar_real.py`, which drives the same shipped hook over a JSON config with
the real stores beneath and a host that can list PRs.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_bar_hook.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402


class Seam(GovCase):
    """The wire itself: registered by the config, called by the tick, absent when unnamed."""

    def body(self, **over):
        one = {"bases": ["integration/s2"], "refs": ["integration/s2", "main"],
               "expected": {"integration/s2": {"required_approvals": "present"}},
               "accounts": {"agent": ["agent-bot"], "owner": ["owner-acct"],
                            "governor": ["gov-bot"]},
               "account": "gov-bot", "settle": 30}
        one.update(over)
        return one

    def test_the_tick_calls_the_bar_and_the_report_carries_it(self):
        governor = self.governor(bar=self.body())
        report = governor.run_tick()
        self.assertIsInstance(getattr(report, "bar", None), dict)
        self.assertIn("drift", report.bar)
        self.assertIn("prs", report.bar)
        self.assertIsNone(report.bar.get("refused"), report.bar.get("refused"))

    def test_a_governor_without_a_bar_block_has_none(self):
        governor = self.governor()
        report = governor.run_tick()
        self.assertEqual(getattr(report, "bar", None), {"state": "absent"})

    def test_the_seam_is_registered_by_name(self):
        import gov
        self.assertIn("bar", gov._SEAMS)
        self.assertIn("bar", gov._SEAMS)


if __name__ == "__main__":
    unittest.main()
