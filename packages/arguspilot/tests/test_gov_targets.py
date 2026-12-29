#!/usr/bin/env python3
"""gov/targets.py: a target's config, validated before dispatch (S7a P2).

AC5 (a target with an invalid config is refused, never defaulted), table 5.1
row 604 (the same write is blocked under a `data_policy` that fails closed and
passes under one that permits it — the clean twin) and row 669 (a config with an
invalid `data_policy` or an unwired scan is refused, and dispatch to it too).

The scanner is S1b's engine behind `core/outbound_scan.py`, the same call the
gate makes, so this file shows the policy's own behaviour rather than a double.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_targets.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402

import interfaces as ifc  # noqa: E402
import outbound_scan  # noqa: E402
import targets  # noqa: E402

SECRET = "AKIA" + "B" * 16          # an invented credential shape, no real key
DOCUMENT = {"key": "t-1", "lane": "s7a/lane-a", "repo": "example/assignment",
            "tracker_ticket": "PROJ-1", "base_ref": "integration/s1",
            "data_policy": {"scan": "secret-engine/v1", "fail_closed": True}}


def document(**over):
    body = dict(DOCUMENT, data_policy=dict(DOCUMENT["data_policy"]))
    body.update(over)
    return body


class Config(unittest.TestCase):
    """AC5: an invalid config is refused, and nothing is defaulted."""

    def test_an_invalid_target_is_refused_not_defaulted(self):
        """Red when dispatch proceeds, or a missing data_policy is defaulted."""
        body = document()
        body.pop("data_policy")
        with self.assertRaises(targets.TargetRefused) as caught:
            targets.read(body)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("data_policy", str(caught.exception))

        for missing in ("key", "lane", "repo", "tracker_ticket", "base_ref"):
            body = document()
            body.pop(missing)
            with self.assertRaises(targets.TargetRefused) as caught:
                targets.read(body)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
            self.assertIn(missing, str(caught.exception))
        body = document(data_policy=None)
        with self.assertRaises(targets.TargetRefused) as caught:
            targets.read(body)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)

    def test_an_unknown_key_and_a_bad_lane_are_refused(self):
        with self.assertRaises(targets.TargetRefused) as caught:
            targets.read(document(extra="x"))
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("extra", str(caught.exception))
        with self.assertRaises(targets.TargetRefused) as caught:
            targets.read(document(lane="s7a/lane a"))
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

    def test_two_targets_with_one_key_are_refused(self):
        good = targets.read(document())
        with self.assertRaises(targets.TargetRefused) as caught:
            targets.read_all([document(), document()])
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        self.assertEqual(good.key, "t-1")

    def test_a_valid_target_reads_and_names_its_policy(self):
        target = targets.read(document())
        self.assertEqual(target.lane, "s7a/lane-a")
        self.assertEqual(target.policy["fail_closed"], True)
        self.assertEqual(targets.require_dispatchable(target), target)


class Policy(unittest.TestCase):
    """Rows 604 and 669: the same write, two policies; an unwired scan refused."""

    def test_the_same_write_is_blocked_and_passes_under_a_permissive_fixture(self):
        """Red when only one arm runs, or an unwired scan is accepted.

        One body, two targets that differ only in `fail_closed`: the writing
        engine is the same, so the difference is the policy and nothing else.
        """
        strict = targets.read(document())
        permissive = targets.read(document(
            key="t-2", data_policy={"scan": "secret-engine/v1",
                                    "fail_closed": False}))
        with self.assertRaises(outbound_scan.OutboundRefused) as caught:
            outbound_scan.require_allowed("write", strict.tracker_ticket,
                                          body=SECRET, policy=strict.policy)
        self.assertIn("secret_hit", caught.exception.reason)
        verdict = outbound_scan.require_allowed(
            "write", permissive.tracker_ticket, body=SECRET,
            policy=permissive.policy)
        self.assertTrue(verdict.allowed)
        self.assertIn("recorded", verdict.reason)

    def test_an_invalid_data_policy_or_unwired_scan_refuses(self):
        """Red when dispatch proceeds to a target whose scan cannot run."""
        cases = [
            {"scan": "no-such-engine", "fail_closed": True},
            {"fail_closed": True},
            {"scan": "secret-engine/v1", "fail_closed": "yes"},
            {"scan": "secret-engine/v1", "fail_closed": True, "unknown": 1},
        ]
        for policy in cases:
            with self.assertRaises(targets.TargetRefused) as caught:
                targets.read(document(data_policy=policy))
            self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED,
                             policy)
        with self.assertRaises(targets.TargetRefused) as caught:
            targets.read(document(data_policy="secret-engine/v1"))
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)

    def test_a_seat_verdict_that_is_not_ok_refuses_dispatch(self):
        target = targets.read(document())
        with self.assertRaises(targets.TargetRefused) as caught:
            targets.require_dispatchable(target, preflight={"ok": False,
                                                            "reason": "dead leg"})
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("dead leg", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
