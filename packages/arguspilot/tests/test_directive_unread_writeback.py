#!/usr/bin/env python3
"""AUT-3#1 (V-6): no write-back from an unread tick; a moved line ends the old row.

(a) A ticket held `unread` on this tick (a crashed or unreadable record) writes
nothing back: the stale pre-edit words are not posted; the next tick that reads
the edited comment records and writes the new words.
(b) A comment's line that moves from PROJ-1 to PROJ-2 (the owner's typo fixed)
ends the PROJ-1 row: only PROJ-2's row stands and is written back there.

Run: python -m unittest test_directive_unread_writeback -v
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


class UnreadWriteBack(gov_kit.GovCase):
    """What an unread tick may not write, and a line that moved."""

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

    def test_an_unread_tick_writes_no_stale_words(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor, "DIRECTIVE %s: rule A (old)" % TICKET,
                           "4401")
        one = self.tick(governor)
        self.assertEqual([row["code"] for row in one.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], one.dispatch)
        self.edit_comment(governor, "4401",
                          "DIRECTIVE %s: rule B (new)" % TICKET)
        register = governor.register()
        original = register.record_directive

        def crash(*args, **kwargs):
            raise RuntimeError("simulated crash on the edited comment")
        register.record_directive = crash
        try:
            two = self.tick(governor)
        finally:
            register.record_directive = original
        self.assertEqual(self.written(governor), [],
                         "an unread tick wrote the stale words back: %r"
                         % ([row.body for row in self.written(governor)],))
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         [], two.dispatch)
        # the next tick reads the edit, records it and supersedes the old row
        three = self.tick(governor)
        self.assertEqual([row["code"] for row in three.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], three.dispatch)
        self.assertEqual([row["text"] for row in
                          governor.register().current_directives(TICKET)],
                         ["rule B (new)"], three.directive_writeback)
        four = self.tick(governor)
        written = self.written(governor)
        self.assertEqual(len(written), 1, four.directive_writeback)
        self.assertIn("rule B (new)", written[0].body)
        self.assertNotIn("rule A (old)", written[0].body)
        self.assertEqual([row["target"] for row in four.dispatch["started"]],
                         ["t-1"], four.dispatch)

    def test_a_line_that_moved_ticket_ends_the_old_ticket_s_row(self):
        targets = [dict(gov_kit.TARGET),
                   dict(gov_kit.TARGET, key="t-2", lane="s7a/lane-b",
                        tracker_ticket=OTHER,
                        selection={"keys": [TICKET, OTHER]})]
        governor = self.governor_on(targets=targets)
        self.owner_channel_ready(governor)
        self.owner_comment(governor,
                           "DIRECTIVE %s: actually meant for P2" % TICKET,
                           "4501")
        one = self.tick(governor)
        self.assertEqual([row["code"] for row in one.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], one.dispatch)
        # the owner fixes the key: the line now names PROJ-2
        self.edit_comment(governor, "4501",
                          "DIRECTIVE %s: actually meant for P2" % OTHER)
        two = self.tick(governor)
        self.assertEqual(governor.register().current_directives(TICKET), [],
                         "the old ticket's row was not ended: %r"
                         % (two.directive_writeback,))
        self.assertEqual([row["text"] for row in
                          governor.register().current_directives(OTHER)],
                         ["actually meant for P2"], two.directive_writeback)
        self.assertEqual(self.written(governor, TICKET), [],
                         "the moved line was written back to its old ticket")
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-1"], two.dispatch)
        three = self.tick(governor)
        self.assertEqual(len(self.written(governor, OTHER)), 1,
                         three.directive_writeback)
        self.assertIn("actually meant for P2",
                      self.written(governor, OTHER)[0].body)


if __name__ == "__main__":
    unittest.main()
