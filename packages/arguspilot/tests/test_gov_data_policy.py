#!/usr/bin/env python3
"""STO-7: a target whose data policy names an unwired scan is not dispatched to.

The plan's owner ruling (row 669) is two sentences — the config is refused, and
dispatch to it is refused — and the second half was the one with no tick over it.
The rule is `gov/targets.py::read`: the policy comes from the target's own
`data_policy`, `ifc.validate_data_policy` checks its shape, and
`outbound_scan.scanner_for` must find a wired engine; anything else is
`policy_refused` with the scan's name, before a slot is taken.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_data_policy.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402


def target(scan):
    return dict(gov_kit.TARGET,
                data_policy={"scan": scan, "fail_closed": True})


class Refused(GovCase):
    def test_an_unwired_scan_refuses_the_dispatch(self):
        governor = self.governor(targets=[target("no-such-engine/v1")])
        report = self.tick(governor)
        dispatch = report.dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["state"], "no_targets", dispatch)
        refused = [one for one in dispatch["refused"]
                   if one.get("target") == gov_kit.TARGET["key"]]
        self.assertEqual(len(refused), 1, dispatch["refused"])
        self.assertEqual(refused[0]["code"], "policy_refused", refused)
        self.assertIn("no-such-engine/v1", refused[0]["detail"], refused)


class Twin(GovCase):
    def test_the_wired_scan_starts_the_lane(self):
        governor = self.governor(targets=[target("secret-engine/v1")])
        report = self.tick(governor)
        dispatch = report.dispatch
        self.assertEqual([one["target"] for one in dispatch["started"]],
                         [gov_kit.TARGET["key"]], dispatch)


if __name__ == "__main__":
    unittest.main()
