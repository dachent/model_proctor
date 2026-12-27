#!/usr/bin/env python3
"""core/quota.py: class quotas and the disk floor (STO-1, GOV-6; 5.1 R9 row).

The free-space readings and the class usage are injected — the real disk is
never measured for a decision, so a healthy workstation cannot make this pass
and a full one cannot make it fail.
"""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "quota.py"
GB = 1024 ** 3


def load():
    spec = importlib.util.spec_from_file_location("_quota_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CapsTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def test_the_contract_caps_are_the_ones_in_plan_3_4(self):
        caps = self.mod.CLASS_CAPS
        self.assertEqual(caps["wt"], 30 * GB)
        self.assertEqual(caps["cache"], 5 * GB)
        self.assertEqual(caps["session"], 5 * GB)
        self.assertEqual(caps["custody_run"], 1 * GB)
        self.assertEqual(caps["custody_total"], 20 * GB)
        self.assertEqual(caps["spool"], 10 * 1024 ** 2)
        self.assertEqual(self.mod.DISK_FLOOR, 50 * GB)

    def test_a_governor_class_is_not_an_agent_class(self):
        self.assertIn("custody_run", self.mod.GOVERNOR_CLASSES)
        self.assertIn("wt", self.mod.AGENT_CLASSES)
        self.assertNotIn("custody_run", self.mod.AGENT_CLASSES)


class GovernorWriteTest(unittest.TestCase):
    """A governor write over a class quota is refused at write."""

    def setUp(self):
        self.mod = load()

    def test_a_custody_run_over_its_cap_is_refused(self):
        with self.assertRaises(self.mod.QuotaRefused) as ctx:
            self.mod.require_write("custody_run", 1 * GB - 10, 100)
        self.assertEqual(ctx.exception.class_name, "custody_run")

    def test_under_the_cap_is_allowed(self):
        self.mod.require_write("custody_run", 100, 100)

    def test_the_total_cap_is_refused_too(self):
        with self.assertRaises(self.mod.QuotaRefused):
            self.mod.require_write("custody_total", 20 * GB - 1, 1024)

    def test_an_unknown_class_is_a_loud_error(self):
        with self.assertRaises(KeyError):
            self.mod.require_write("nonsense", 0, 1)


class TickTest(unittest.TestCase):
    """One injected reading, one decision: the pause lands in a single tick."""

    def setUp(self):
        self.mod = load()

    def decide(self, usage=None, free=100 * GB, **over):
        measured = usage if usage is not None else {"wt": 1 * GB, "cache": 0,
                                                    "session": 0}
        return self.mod.decide_tick(usage=measured, free_bytes=free, **over)

    def test_under_the_caps_dispatch_continues(self):
        decision = self.decide()
        self.assertFalse(decision.paused)
        self.assertEqual(decision.reasons, ())

    def test_a_missing_reading_pauses_instead_of_counting_zero(self):
        decision = self.decide(usage={"wt": 1 * GB, "cache": 0})
        self.assertTrue(decision.paused)
        self.assertEqual(decision.reasons[0]["term"], "reading_missing")
        self.assertIn("session", decision.reasons[0]["reading"])

    def test_a_none_free_space_pauses_instead_of_raising(self):
        decision = self.mod.decide_tick(usage={"wt": 0, "cache": 0, "session": 0},
                                        free_bytes=None)
        self.assertTrue(decision.paused)
        self.assertEqual(decision.reasons[0]["term"], "reading_missing")
        self.assertEqual(decision.reasons[0]["reading"], "free_bytes")

    def test_a_none_class_reading_pauses(self):
        decision = self.decide(usage={"wt": None, "cache": 0, "session": 0})
        self.assertTrue(decision.paused)
        self.assertIn("class:wt", decision.reasons[0]["reading"])

    def test_free_space_below_the_floor_pauses_in_one_tick(self):
        decision = self.decide(free=49 * GB)
        self.assertTrue(decision.paused)
        self.assertEqual(len(decision.reasons), 1)
        self.assertEqual(decision.reasons[0]["term"], "disk_floor")
        self.assertEqual(decision.reasons[0]["floor"], 50 * GB)

    def test_the_floor_is_inclusive(self):
        """At the floor the disk term is 0, so dispatch pauses (plan 3.4)."""
        self.assertTrue(self.decide(free=50 * GB).paused)

    def test_the_disk_term_recovers_with_the_reading(self):
        self.assertTrue(self.decide(free=49 * GB).paused)
        self.assertFalse(self.decide(free=51 * GB).paused)

    def test_an_over_quota_class_pauses_in_one_tick(self):
        decision = self.decide(usage={"wt": 31 * GB})
        self.assertTrue(decision.paused)
        self.assertEqual(decision.reasons[0]["term"], "class_quota")
        self.assertEqual(decision.reasons[0]["class"], "wt")
        self.assertEqual(decision.reasons[0]["cap"], 30 * GB)

    def test_the_pause_ends_that_class_lease(self):
        decision = self.decide(usage={"cache": 6 * GB})
        self.assertEqual(decision.ended_leases, ("cache",))

    def test_two_reasons_are_both_named(self):
        decision = self.decide(usage={"wt": 31 * GB, "cache": 0, "session": 0},
                               free=10 * GB)
        terms = {reason["term"] for reason in decision.reasons}
        self.assertEqual(terms, {"disk_floor", "class_quota"})

    def test_a_lease_grant_over_the_cap_is_refused(self):
        with self.assertRaises(self.mod.QuotaRefused):
            self.mod.lease_allowed("wt", 30 * GB - 100, 1 * GB)

    def test_a_lease_grant_under_the_cap_is_allowed(self):
        self.mod.lease_allowed("wt", 1 * GB, 1 * GB)

    def test_the_policy_declares_the_lease_size_and_reading_source(self):
        self.assertEqual(self.mod.WORKTREE_LEASE_BYTES, 1536 * 1024 ** 2)
        self.assertEqual(self.mod.READING_SOURCE, "injected")


if __name__ == "__main__":
    unittest.main()
