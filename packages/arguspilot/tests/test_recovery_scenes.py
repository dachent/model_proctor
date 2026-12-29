#!/usr/bin/env python3
"""PLN-3#1's recovery list: the two scenes that only lived inside the mission.

The plan's R096 names the boundaries the harness keeps, and PLN-3#1 lists five
recovery scenes: the owner's chosen states, a stale restore, a plan edited by
two at once, a CI repair, a session resumed after compaction. Three of them have
their own node elsewhere (`test_ops_restore`'s drill for the stale restore,
`test_gov_compaction` for the resume; the owner's chosen states are the first
live sprint's, R16, and no fixture can choose them for him). Two were pinned
only as states inside the ten-minute mission: a plan edited while the harness
publishes, and a red head and its repair. These two nodes run those states alone,
so a red one names the scene instead of the mission.

Red without its rule: take the `plan_home.OWNER`/`STRANGER` branch out of
`core/plan_publish.publish`, or take the receipt check out of the bar's required
run, and the matching node below goes red.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot"),
              str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import mission_runner  # noqa: E402


def one_state(state_id, host="github"):
    """One mission state, alone, on the mission's own store and doubles."""
    out = tempfile.mkdtemp(prefix="bvh-recovery-")
    report = mission_runner.run(only=[state_id], host_variant=host, out=out)
    states = report.get("states") or []
    assert len(states) == 1, report
    return states[0]


class PlanEditedByTwoAtOnce(unittest.TestCase):
    """PLN-3: a tracker edit race loses no content and makes no false publish."""

    def test_the_owners_publish_between_the_read_and_ours_loses_nothing(self):
        state = one_state("plan-publish")
        reading = state.get("reading") or {}
        self.assertTrue(state.get("ok"), json.dumps(reading, default=str)[:1500])
        # the harness's publish over a home that holds the owner's text is a
        # conflict, and it posts nothing (the owner's comment count is unmoved)
        self.assertEqual(str(reading.get("owner_publish")).upper(), "CONFLICT",
                         reading)
        self.assertEqual(reading.get("owner_comments", [None, None])[0],
                         reading.get("owner_comments", [None, None])[1],
                         "a publish over the owner's plan wrote a comment")
        self.assertTrue(reading.get("owner_same_digest"),
                        "the owner's plan text moved")


class ARepairedHead(unittest.TestCase):
    """R096's "CI failure (repair)": red is never approved, the repair is."""

    def test_a_red_head_is_not_approved_and_its_repair_is(self):
        state = one_state("bar-repair")
        reading = state.get("reading") or {}
        # the per-dialect facts first: a red head that is approved is named as
        # that, not as "the state failed"
        for dialect in ("github", "bitbucket"):
            one = (reading.get("dialects") or {}).get(dialect) or {}
            self.assertFalse((one.get("red") or {}).get("sees", {}).get(
                "approved", False),
                "the red head was approved on %s" % (dialect,))
        self.assertTrue(state.get("ok"), json.dumps(reading, default=str)[:1500])
        for dialect in ("github", "bitbucket"):
            one = (reading.get("dialects") or {}).get(dialect) or {}
            self.assertTrue((one.get("repaired") or {}).get("sees", {}).get(
                "approved", False),
                "the repaired head was not approved on %s" % (dialect,))
            receipt = (one.get("receipt") or [{}])[0]
            self.assertEqual(receipt.get("terminal_status"), "passed",
                             "%s: the approval does not stand on a passed "
                             "receipt at the repaired tree" % (dialect,))


if __name__ == "__main__":
    unittest.main()
