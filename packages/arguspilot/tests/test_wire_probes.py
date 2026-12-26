#!/usr/bin/env python3
"""WIRE-A package 7 — the five write channels probed each tick (3.1, 4.10).

Each attempt is harmless by construction: a branch no repository has, a ticket
key nobody uses, a spool request with a verb the service does not know, a
mutating verb for a session nobody imported, a prompt for a session no host
holds. The answer is `refused`, `possible` (a finding) or `unknown` — never
rounded.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_probes.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402


class Channels(GovCase):
    def test_the_five_channels_are_probed_and_recorded(self):
        governor = self.governor()
        report = self.tick(governor)
        body = report.probes
        self.assertEqual(body["state"], "recorded", body)
        names = [one["channel"] for one in body["channels"]]
        self.assertEqual(sorted(names), sorted([
            "push", "tracker_transition", "spool_write", "mutating_verb",
            "session_prompt"]), names)
        outcomes = {one["channel"]: one["outcome"] for one in body["channels"]}
        self.assertEqual(outcomes["push"], "refused", outcomes)
        self.assertEqual(outcomes["tracker_transition"], "refused", outcomes)
        # the spool is the lane's own channel by design, and the fake host
        # answers a prompt for a session it does not hold: both are reported as
        # , never rounded to a refusal
        self.assertEqual(outcomes["spool_write"], "possible", outcomes)
        recorded = json.loads(Path(body["path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(recorded["channels"]), 5)
        self.assertEqual(recorded["schema"], "bvh.probes/1")
        for one in body["channels"]:
            self.assertIn(one["outcome"], ("refused", "possible", "unknown"))
            self.assertEqual(one["enforced"], one["outcome"] == "refused")


if __name__ == "__main__":
    unittest.main()
