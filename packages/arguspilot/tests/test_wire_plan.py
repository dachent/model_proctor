#!/usr/bin/env python3
"""WIRE-A package 2 — PLN-3 and PLN-2 through the real governor tick.

The governor's `plan` seam (`gov/dispatch.py:_plan`) was a hook nobody filled:
without a project it answers "no plan gate". A CFG-1 project fills it with
`core/plan_publish.dispatchable`, so:

  * a ticket whose plan is not published, not the ledger's current one, or not
    approved for that digest starts no coding lane, and the refusal names which;
  * an owner-authored plan is used as it is (PLN-2): the same digest the home
    holds is the digest the run starts on, and no council round is needed;
  * a home that moved after the plan was recorded starts nothing.

Every test is the shipped path: `tick.Governor(config)`, the `fake` family, the
default clock.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_plan.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402

import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET


class PlanGate(GovCase):
    """PLN-3: never code an unpublished plan."""

    def test_a_ticket_with_no_current_plan_starts_nothing(self):
        governor = self.governor(project=kit.project(), plans=False)
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        self.assertEqual(self.host(governor).sessions, {})
        (one,) = [row for row in body["refused"] if row["target"] == "t-1"]
        # the refusal is the plan module's own: no current plan, or a plan on
        # the home that cannot be attributed to the owner (both are "no usable
        # plan" and both start nothing)
        self.assertTrue(str(one["code"]).startswith("plan_"), one)
        self.assertIn("plan", one["detail"])
        self.assertEqual(body["readiness"]["status"], "READY",
                         "the board is fine; the plan is what refuses")

    def test_an_owner_plan_is_used_as_it_is_and_binds_the_run(self):
        import plan_home
        governor = self.governor(project=kit.project())
        answer = kit.seed_owner_plan(self, governor)
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual([one["target"] for one in body["started"]], ["t-1"],
                         body)
        started = body["started"][0]
        self.assertEqual(started["plan"], answer.digest, started)
        self.assertEqual(started["plan"], plan_home.digest_of(kit.PLAN),
                         "the digest is the text's own")
        self.assertEqual(
            {row["verdict"] for row in self.conn.execute(
                "SELECT verdict FROM plan_rounds")}, set(),
            "PLN-2: an owner plan takes no plan council")
        current = plan_home.current(self.conn, TICKET)
        self.assertEqual(current["digest"], started["plan"])
        # the run's own event carries the digest the lane started on (PLN-5)
        run = started["run"]["run_id"]
        payloads = [row["payload"] for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='run' AND entity_id=?",
            (run,))]
        self.assertTrue(any(started["plan"] in (text or "")
                            for text in payloads),
                        "the run's start event names the plan digest")

    def test_a_home_that_moved_after_the_record_starts_nothing(self):
        import plan_home
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        moved = kit.PLAN + "3. The owner edited it while nobody looked.\n"
        governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            "comment:1", plan_home.digest_of(moved), "v2", moved)
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        (one,) = [row for row in body["refused"] if row["target"] == "t-1"]
        self.assertEqual(one["code"], "plan_publish_refused", one)
        self.assertIn("moved", one["detail"])

    def test_a_home_that_lost_its_plan_starts_nothing(self):
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            "", "", "v2", None)
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        (one,) = [row for row in body["refused"] if row["target"] == "t-1"]
        self.assertIn("no plan", one["detail"])

    def test_a_harness_plan_without_a_pass_starts_nothing(self):
        import plan_home
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        # the same text, but the row is the harness's own and no round passed
        digest = plan_home.digest_of(kit.PLAN)
        self.conn.execute("UPDATE plans SET digest_source='read_back' "
                          "WHERE ticket_key=?", (TICKET,))
        self.conn.commit()
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        (one,) = [row for row in body["refused"] if row["target"] == "t-1"]
        self.assertIn("not approved", one["detail"])
        self.assertEqual(digest, plan_home.current(self.conn, TICKET)["digest"])

    def test_no_project_leaves_the_seam_unfilled_and_starts_as_before(self):
        report = self.tick(self.governor())
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], "the fixture governor has no plan gate")


if __name__ == "__main__":
    import json  # noqa: F401 - named for the reader of the payloads above
    unittest.main()
