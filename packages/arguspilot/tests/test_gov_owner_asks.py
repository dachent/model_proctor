#!/usr/bin/env python3
"""AUT-5: the governor itself produces the step and setting questions.

Until train 8 the only ask a shipped caller built was the Done question
(`gov/dispatch.ask_done`), so the filter's step and setting rules were proven
only on questions a test wrote. `gov/owner_asks.py` now builds them from the
stores the tick already read, and every one goes through `filter_ask` and the
governor's own page writer:

  * a governed ticket the ledger holds no plan for asks the owner for the step
    the project config makes theirs (`owner_only_steps`), and the message is
    written on the ticket;
  * the same step with the agent's own tools holding it (`agent_tools`) is
    refused `ask_agent_can_do` — a named row, and no message;
  * the harness's own project with a mandatory setting that reads absent asks
    the owner about that one setting;
  * another project's missing setting is refused `ask_foreign_setting_missing`:
    dispatch is refused, the owner is not asked to change it.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_owner_asks.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET


class Base(GovCase):
    def project(self, **over):
        body = json.loads(json.dumps(gov_kit.PROJECT))
        body.update(over)
        return body

    def comments(self, governor):
        return [one.body for one in
                governor._raw_tracker.read_comments(TICKET)]

    def texts(self, report):
        return [one.get("text") or "" for one in report.asks["owner"]["asked"]]

    def refused(self, report):
        return [one.get("code") for one in report.asks["owner"]["refused"]]


class Step(Base):
    """A ticket with no plan: the step is the owner's, or the agent's."""

    def governor_without_plan(self, **project):
        return self.governor(project=self.project(**project), plans=False)

    def test_the_owners_step_is_asked_and_written_on_the_ticket(self):
        governor = self.governor_without_plan(
            owner_only_steps=["publish the plan"])
        report = self.tick(governor)
        owner = report.asks["owner"]
        self.assertEqual([one["id"] for one in owner["asked"]],
                         ["step:publish-plan:%s" % TICKET], owner)
        self.assertEqual(owner["asked"][0]["state"], "delivered", owner)
        bodies = self.comments(governor)
        self.assertTrue([body for body in bodies
                         if TICKET in body and "plan" in body], bodies)

    def test_a_step_the_agent_can_do_is_refused_and_not_written(self):
        governor = self.governor_without_plan(agent_tools=["publish_plan"])
        report = self.tick(governor)
        owner = report.asks["owner"]
        self.assertIn("ask_agent_can_do", self.refused(report), owner)
        self.assertEqual(owner["asked"], [], owner)
        self.assertFalse([body for body in self.comments(governor)
                          if TICKET in body and "plan is yours" in body])


class Setting(Base):
    """The CFG-2 reading refuses; whose setting it is decides the ask."""

    def governor_with_a_refused_setting(self, project_id):
        body = self.project(project_id=project_id)
        governor = self.governor(project=body)
        host = governor._raw_code_host
        answers = host.read_settings

        def read_settings(ref):
            if ref == "main":
                raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the host states nothing for main")
            return answers(ref)

        host.read_settings = read_settings
        return governor

    def test_the_harnesss_own_setting_is_asked(self):
        governor = self.governor_with_a_refused_setting("harness")
        report = self.tick(governor)
        owner = report.asks["owner"]
        asked = [one for one in owner["asked"]
                 if str(one["id"]).startswith("setting:")]
        self.assertEqual(len(asked), 1, owner)
        self.assertEqual(asked[0]["state"], "delivered", owner)
        bodies = self.comments(governor)
        self.assertTrue([body for body in bodies
                         if "setting no_direct_push reads unreadable" in body],
                        bodies)

    def test_another_projects_setting_is_refused_not_asked(self):
        governor = self.governor_with_a_refused_setting("proj-kit")
        report = self.tick(governor)
        owner = report.asks["owner"]
        self.assertIn("ask_foreign_setting_missing", self.refused(report), owner)
        self.assertEqual([one for one in owner["asked"]
                          if str(one["id"]).startswith("setting:")], [], owner)


if __name__ == "__main__":
    unittest.main()
