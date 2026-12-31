#!/usr/bin/env python3
"""AUT-3#1 (V-4): a hold without a ticket holds every ticket of the tick, and a
failed record holds the ticket the line names.

(a) The stage cannot start (its own setup fails): the ticketless `unread` hold
holds every ticket of this tick, so none starts without its directive.
(b) A comment on PROJ-1 carries `DIRECTIVE PROJ-2:` and the record step crashes
on it: the hold names PROJ-2 (the ticket the line names), so PROJ-2 does not
start without its directive, and PROJ-1 is free.

Run: python -m unittest test_directive_holds_by_ticket -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot"),
              str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import gov_kit  # noqa: E402

TICKET = "PROJ-1"
OTHER = "PROJ-2"
OWNER = "acct-owner"
KEY_PREFIX = "bvh:directive:"


class HoldsByTicket(gov_kit.GovCase):
    """The hold's ticket is the ticket it holds."""

    def project(self):
        body = gov_kit.Roots.project_for([dict(gov_kit.TARGET)])
        body["tracker"]["owner"] = OWNER
        body["tracker"]["kind"] = "jira"
        return body

    def governor_on(self, targets=None, **over):
        if targets is None:
            targets = [dict(gov_kit.TARGET)]
        body = gov_kit.Roots.project_for(targets)
        body["tracker"]["owner"] = OWNER
        body["tracker"]["kind"] = "jira"
        over.setdefault("targets", targets)
        over.setdefault("project", body)
        return self.governor(**over)

    def owner_channel_ready(self, governor, ticket=TICKET):
        import pages as pages_module
        governor._raw_tracker.author = "gov-bot"
        pages_module.page(governor.store(), governor.store().connection(),
                          governor.writer(), governor.tracker,
                          ticket=ticket, key="bvh:test-page:%s" % ticket,
                          code="note", text="a page of ours on the ticket")

    def owner_comment(self, governor, body, comment_id, ticket=TICKET):
        governor._raw_tracker.comments.setdefault(ticket, []).append(ifc.Comment(
            comment_id=comment_id, author_id=OWNER,
            at="2026-12-31T00:00:00Z", body=body, key=None))

    def written(self, governor, ticket):
        return [row for row in (governor._raw_tracker.comments.get(ticket)
                                or ())
                if KEY_PREFIX in str(getattr(row, "key", "") or "")]

    def test_a_stage_that_cannot_start_holds_every_ticket_of_the_tick(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor, "DIRECTIVE %s: never touch billing" % TICKET,
                           "4301")
        import directive_writeback

        def broken(governor):
            raise RuntimeError("the target list cannot be read")
        with mock.patch.object(directive_writeback, "target_tickets", broken):
            one = self.tick(governor)
        self.assertEqual([row["target"] for row in one.dispatch["started"]],
                         [], "a ticketless hold started the ticket: %r"
                         % (one.dispatch,))
        refused = [row for row in one.dispatch["refused"]
                   if row.get("target") == "t-1"]
        self.assertEqual([row["code"] for row in refused], [ifc.ADAPTER_UNKNOWN],
                         one.dispatch)

    def test_a_record_crash_holds_the_ticket_the_line_names(self):
        targets = [dict(gov_kit.TARGET),
                   dict(gov_kit.TARGET, key="t-2", lane="s7a/lane-b",
                        tracker_ticket=OTHER,
                        selection={"keys": [TICKET, OTHER]})]
        governor = self.governor_on(targets=targets)
        self.owner_channel_ready(governor)
        self.owner_comment(governor,
                           "DIRECTIVE %s: never touch billing on P2" % OTHER,
                           "4302")
        register = governor.register()
        original = register.record_directive

        def crash(*args, **kwargs):
            raise RuntimeError("simulated crash on the named ticket")
        register.record_directive = crash
        try:
            one = self.tick(governor)
        finally:
            register.record_directive = original
        held = [row for row in one.directive_writeback["held"]
                if row.get("kind") == "unread"]
        self.assertEqual([row.get("ticket") for row in held], [OTHER],
                         "the hold did not name the line's ticket: %r"
                         % (one.directive_writeback,))
        self.assertEqual([row["target"] for row in one.dispatch["started"]],
                         ["t-1"], "a cross-ticket crash stopped the wrong "
                                  "ticket or started the named one: %r"
                         % (one.dispatch,))
        self.assertEqual([row["code"] for row in one.dispatch["refused"]
                          if row.get("target") == "t-2"],
                         [ifc.ADAPTER_UNKNOWN], one.dispatch)
        # the next tick records it, the one after writes it back to PROJ-2
        two = self.tick(governor)
        self.assertEqual([row["text"] for row in
                          governor.register().directives(OTHER)],
                         ["never touch billing on P2"], two.directive_writeback)
        three = self.tick(governor)
        self.assertEqual(len(self.written(governor, OTHER)), 1,
                         three.directive_writeback)
        self.assertEqual([row["target"] for row in three.dispatch["started"]],
                         ["t-2"], three.dispatch)


if __name__ == "__main__":
    unittest.main()
