#!/usr/bin/env python3
"""AUT-3#1 (I-1): the write-back goes by the register's rows, not by the comments.

A recorded directive is a row. Deleting the owner's comment after the row was
recorded does not undo it and does not lock the ticket: the next tick writes the
row back and starts. A directive recorded before any comment (a row the register
holds, naming its ticket) is written back the same way. A `DIRECTIVE PROJ-2:`
line posted on PROJ-1's thread counts for PROJ-2: the row names its ticket, and
the write-back goes to that ticket.

Run: python -m unittest test_directive_rows -v
"""
import sys
import unittest
from pathlib import Path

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
DIRECTIVE = "DIRECTIVE %s: use the shared scanner" % TICKET
KEY_PREFIX = "bvh:directive:"


class DirectiveRows(gov_kit.GovCase):
    """The rows the register holds decide the write-back, not the visible words."""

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
        """One page of ours on the ticket: the platform's word for our account."""
        import pages as pages_module
        governor._raw_tracker.author = "gov-bot"
        pages_module.page(governor.store(), governor.store().connection(),
                          governor.writer(), governor.tracker,
                          ticket=ticket, key="bvh:test-page:%s" % ticket,
                          code="note", text="a page of ours on the ticket")

    def owner_comment(self, governor, body=DIRECTIVE, author=OWNER,
                      comment_id="3001", ticket=TICKET):
        governor._raw_tracker.comments.setdefault(ticket, []).append(ifc.Comment(
            comment_id=comment_id, author_id=author,
            at="2026-12-31T00:00:00Z", body=body, key=None))

    def comments_with(self, governor, ticket, word):
        return [row for row in (governor._raw_tracker.comments.get(ticket)
                                or ())
                if word in str(getattr(row, "key", "") or "")]

    def refused_codes(self, tick, target="t-1"):
        return [row["code"] for row in tick.dispatch["refused"]
                if row.get("target") == target]

    def test_a_deleted_comment_does_not_undo_its_recorded_directive(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        one = self.tick(governor)
        self.assertEqual(self.refused_codes(one), ["directive_unwritten"])
        rows = governor.register().directives(TICKET)
        self.assertEqual(len(rows), 1, rows)
        # the owner deletes the comment; the directive row stands
        governor._raw_tracker.comments[TICKET] = [
            row for row in governor._raw_tracker.comments[TICKET]
            if str(getattr(row, "comment_id", "")) != "3001"]
        two = self.tick(governor)
        written = self.comments_with(governor, TICKET, KEY_PREFIX)
        self.assertEqual(len(written), 1,
                         "the recorded directive was not written back: %r"
                         % (two.directive_writeback,))
        self.assertIsNotNone(governor.register().directives(TICKET)[0]
                             ["written_back_at"])
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-1"], two.dispatch)

    def test_a_directive_recorded_before_any_comment_is_written_back(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        register = governor.register()
        register.record_ruling(ifc.Ruling(
            ruling_id="R-ext-1", kind="directive", text="keep strict mode",
            text_hash="", source_id="jira:comment:9", author_kind="owner"))
        register.record_directive("R-ext-1", "keep strict mode",
                                  ticket_key=TICKET)
        one = self.tick(governor)
        written = self.comments_with(governor, TICKET, KEY_PREFIX)
        self.assertEqual(len(written), 1,
                         "a register row with no owner comment was not written "
                         "back: %r" % (one.directive_writeback,))
        self.assertIsNotNone(register.directives(TICKET)[0]["written_back_at"])
        self.assertEqual([row["target"] for row in one.dispatch["started"]],
                         ["t-1"], one.dispatch)

    def test_a_line_for_another_ticket_is_written_back_to_that_ticket(self):
        targets = [dict(gov_kit.TARGET),
                   dict(gov_kit.TARGET, key="t-2", lane="s7a/lane-b",
                        tracker_ticket=OTHER,
                        selection={"keys": [TICKET, OTHER]})]
        governor = self.governor_on(targets=targets)
        self.owner_channel_ready(governor)
        self.owner_comment(governor,
                           body="DIRECTIVE %s: cross-posted rule" % OTHER,
                           comment_id="3101")
        one = self.tick(governor)
        rows = governor.register().directives(OTHER)
        self.assertEqual([row["ticket_key"] for row in rows], [OTHER], rows)
        self.assertEqual(self.refused_codes(one, "t-2"),
                         ["directive_unwritten"])
        two = self.tick(governor)
        written = self.comments_with(governor, OTHER, KEY_PREFIX)
        self.assertEqual(len(written), 1,
                         "the cross-ticket row was not written back to %s: %r"
                         % (OTHER, two.directive_writeback))
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-2"], two.dispatch)


if __name__ == "__main__":
    unittest.main()
