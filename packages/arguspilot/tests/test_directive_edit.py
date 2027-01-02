#!/usr/bin/env python3
"""AUT-3#1 (I-4): one row per directive line, and edited words replace the old.

A comment's lines are separate directives (comment id + the line's own hash), so
two lines are two rows. An edited comment's new words are a new row that replaces
the old one by name: only the edited words are written back. A line naming
another ticket counts for that ticket.

Run: python -m unittest test_directive_edit -v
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
KEY_PREFIX = "bvh:directive:"


class DirectiveLines(gov_kit.GovCase):
    """The comment id and the line's own hash are the row's name."""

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

    def owner_comment(self, governor, body, comment_id="3001", ticket=TICKET):
        governor._raw_tracker.comments.setdefault(ticket, []).append(ifc.Comment(
            comment_id=comment_id, author_id=OWNER,
            at="2026-12-31T00:00:00Z", body=body, key=None))

    def edit_comment(self, governor, comment_id, body, ticket=TICKET):
        rows = governor._raw_tracker.comments.get(ticket) or []
        governor._raw_tracker.comments[ticket] = [
            ifc.Comment(row.comment_id, row.author_id, row.at, body=body,
                        key=getattr(row, "key", None))
            if str(row.comment_id) == str(comment_id) else row
            for row in rows]

    def written(self, governor, ticket=TICKET):
        return [row for row in (governor._raw_tracker.comments.get(ticket)
                                or ())
                if KEY_PREFIX in str(getattr(row, "key", "") or "")]

    def refused_codes(self, tick, target="t-1"):
        return [row["code"] for row in tick.dispatch["refused"]
                if row.get("target") == target]

    def test_edited_words_replace_the_old_directive_by_name(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor, "DIRECTIVE %s: rule A" % TICKET)
        one = self.tick(governor)
        self.assertEqual(self.refused_codes(one), ["directive_unwritten"])
        before = governor.register().directives(TICKET)
        self.assertEqual([row["text"] for row in before], ["rule A"])
        # the owner edits the same comment before the write-back
        self.edit_comment(governor, "3001",
                          "DIRECTIVE %s: rule B (EDITED)" % TICKET)
        two = self.tick(governor)
        rows = governor.register().directives(TICKET)
        texts = sorted(row["text"] for row in rows)
        self.assertEqual(texts, ["rule A", "rule B (EDITED)"],
                         "the edited line made no new row: %r"
                         % (two.directive_writeback,))
        # the new row was recorded this tick: the next tick writes it back, and
        # only the edited words go out (the old row is history, named)
        self.assertEqual(self.written(governor), [], two.directive_writeback)
        three = self.tick(governor)
        written = self.written(governor)
        self.assertEqual(len(written), 1,
                         "the superseded words were written back: %r"
                         % ([row.body for row in written],))
        self.assertIn("rule B (EDITED)", written[0].body)
        self.assertNotIn("rule A", written[0].body,
                         "the old words were written back after the edit")
        self.assertEqual([row["target"] for row in three.dispatch["started"]],
                         ["t-1"], three.dispatch)

    def test_two_lines_one_comment_are_two_rows_and_two_write_backs(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor,
                           "DIRECTIVE %s: first rule\n"
                           "DIRECTIVE %s: second rule" % (TICKET, TICKET))
        one = self.tick(governor)
        rows = governor.register().directives(TICKET)
        self.assertEqual(sorted(row["text"] for row in rows),
                         ["first rule", "second rule"],
                         "a line of the comment was dropped: %r"
                         % (one.directive_writeback,))
        self.assertEqual(self.refused_codes(one), ["directive_unwritten"])
        two = self.tick(governor)
        written = self.written(governor)
        self.assertEqual(sorted(row.body.splitlines()[0] for row in written),
                         ["first rule", "second rule"], two.directive_writeback)
        self.assertTrue(all(row["written_back_at"] for row in
                            governor.register().directives(TICKET)))
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-1"], two.dispatch)

    def test_two_lines_for_two_tickets_are_two_rows_and_no_crash(self):
        targets = [dict(gov_kit.TARGET),
                   dict(gov_kit.TARGET, key="t-2", lane="s7a/lane-b",
                        tracker_ticket=OTHER,
                        selection={"keys": [TICKET, OTHER]})]
        governor = self.governor_on(targets=targets)
        self.owner_channel_ready(governor)
        self.owner_comment(governor,
                           "DIRECTIVE %s: cross-ticket rule\n"
                           "DIRECTIVE %s: own rule" % (OTHER, TICKET),
                           comment_id="3011")
        one = self.tick(governor)
        self.assertEqual([row["text"] for row in
                          governor.register().directives(OTHER)],
                         ["cross-ticket rule"], one.directive_writeback)
        self.assertEqual([row["text"] for row in
                          governor.register().directives(TICKET)],
                         ["own rule"], one.directive_writeback)
        self.assertEqual(self.refused_codes(one, "t-1"),
                         ["directive_unwritten"])
        self.assertEqual(self.refused_codes(one, "t-2"),
                         ["directive_unwritten"])
        two = self.tick(governor)
        self.assertEqual(len(self.written(governor, TICKET)), 1,
                         two.directive_writeback)
        self.assertEqual(len(self.written(governor, OTHER)), 1,
                         two.directive_writeback)
        self.assertEqual(sorted(row["target"] for row in
                                two.dispatch["started"]),
                         ["t-1", "t-2"], two.dispatch)


if __name__ == "__main__":
    unittest.main()
