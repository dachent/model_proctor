#!/usr/bin/env python3
"""PLN-5#2 and PLN-5#1: unrelated ticket edits are not material; a stale digest
never ends a pause.

PLN-5#2: "an unrelated ticket edit (label, comment) does not [pause]". The
pinned node relabelled the plan locator and version; it never edited the
ticket's own fields or left an unrelated comment. A ticket *label* has no
carrier here — `core/interfaces.py:454-462`'s `TicketView` carries no labels —
so the node edits the fields the tracker does carry (title and dependencies)
and leaves an unrelated comment, and asserts the run stays ACTIVE with no
pause row.

PLN-5#1: "a material edit to the published plan during coding pauses the lane
and re-verifies the digest". Two nodes: the tick pauses on a material edit, and
the owner's stale line — naming the digest the run started on — ends nothing
while the line naming the home's digest ends the pause. The shipped caller
(`gov/plan_pause.py`) filters a stale line before `plan_watch.resume`; the
refusal itself is asserted on `plan_watch.resume`, the one function that
re-verifies, with the owner's stale act registered the way the tick registers
it.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_plan_watch.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import plan_home  # noqa: E402
import plan_watch  # noqa: E402
import test_gov_plan_pause as fixture  # noqa: E402
#: `fixture.Base`'s own base is the bare name `GovCase`, and count_tests resolves
#: an ancestor's base in the module of the class it reads; bind it here.
from gov_kit import GovCase  # noqa: E402,F401

TICKET = gov_kit.adapter_doubles.TICKET
EDITED = fixture.EDITED
DIGEST_EDITED = plan_home.digest_of(EDITED)
DIGEST_STARTED = gov_kit.KIT_PLAN["digest"]


class Unrelated(fixture.Base):
    def test_a_ticket_title_edit_is_not_a_plan_change(self):
        governor = self.governor_with_owner()
        self.tick(governor)
        row = self.run_row(governor)
        self.assertEqual(row["state"], "ACTIVE", row)
        # the platform's own edit of the ticket's fields (no label exists in the
        # interface): the plan text is read through `read_plan` and untouched
        import dataclasses
        tickets = governor._raw_tracker.tickets
        one = tickets[TICKET]
        # an unrelated edit to the ticket's own fields (a label in the
        # tracker's words, here the title and dependencies), not its plan
        tickets[TICKET] = dataclasses.replace(
            one, title="a new title on the ticket",
            dependencies=tuple(one.dependencies) + ("PROJ-9",))
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "ACTIVE",
                         report.plan_pause)
        self.assertEqual(report.plan_pause["paused"], [], report.plan_pause)
        self.assertNotIn("plan_paused", self.paused_codes(report),
                         report.dispatch)

    def test_an_unrelated_comment_is_not_a_plan_change(self):
        governor = self.governor_with_owner()
        self.tick(governor)
        self.answer(governor, "an ordinary note about the weather",
                    comment_id="3002")
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "ACTIVE",
                         report.plan_pause)
        self.assertEqual(report.plan_pause["paused"], [], report.plan_pause)

    def test_a_material_edit_does_pause_the_lane(self):
        # the control: the same tick, the plan's own digest moved
        governor = self.governor_with_owner()
        self.tick(governor)
        self.edit_plan(governor)
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "PAUSED",
                         report.plan_pause)
        self.assertEqual(len(report.plan_pause["paused"]), 1,
                         report.plan_pause)


class StaleDigest(fixture.Base):
    def paused(self):
        governor = self.governor_with_owner()
        self.tick(governor)
        self.edit_plan(governor)
        self.tick(governor)
        run = self.run_row(governor)
        self.assertEqual(run["state"], "PAUSED", run)
        return governor, run

    def owner_line(self, governor, digest, source):
        """An owner's ruling carrying one PLAN line, as the tick records it."""
        import grant_register
        register = grant_register.AuthorityRegister(governor.store())
        register.record_ruling(ifc.Ruling(
            ruling_id="line-%s" % source.replace(":", "-"), kind="owner_rule",
            text=plan_home.owner_line(TICKET, digest), text_hash="",
            source_id=source, author_kind="owner"))
        return source

    def test_a_stale_line_ends_nothing_and_the_current_line_ends_the_pause(self):
        governor, run = self.paused()
        # the owner's own line for the digest the run started on: the shipped
        # tick finds no line for the home's digest, and the pause stands
        stale = self.owner_line(governor, DIGEST_STARTED, "jira:comment:770")
        self.answer(governor, plan_home.owner_line(TICKET, DIGEST_STARTED),
                    comment_id="770")
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "PAUSED",
                         report.plan_pause)
        self.assertEqual(report.plan_pause["resumed"], [], report.plan_pause)
        # the one function that re-verifies: the stale act is refused, and the
        # act naming the home's digest now is accepted
        with self.assertRaises(plan_watch.PlanRefused) as caught:
            plan_watch.resume(governor.store(), governor.store().connection(),
                              run["id"], stale, home=governor.tracker)
        self.assertEqual(caught.exception.code, "plan_pause_owner_only")
        current = self.owner_line(governor, DIGEST_EDITED, "jira:comment:771")
        resumed = plan_watch.resume(governor.store(),
                                    governor.store().connection(), run["id"],
                                    current, home=governor.tracker)
        self.assertEqual(resumed.status, plan_watch.RESUMED)
        self.assertEqual(self.run_row(governor)["state"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
