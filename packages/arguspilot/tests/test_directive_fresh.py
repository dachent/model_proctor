#!/usr/bin/env python3
"""AUT-3#1 (I-2): a fresh ticket's owner account comes from the tracker itself.

On a ticket the governor never paged there is no comment of ours to state our
account. The platform's own "who am I" answers it, so the owner's directive on a
fresh ticket is read, recorded, and refuses the start until it is written back.
A thread that cannot be read is not "no directives": that ticket is held, named,
and it does not start.

Run: python -m unittest test_directive_fresh -v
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
OWNER = "acct-owner"
DIRECTIVE = "DIRECTIVE %s: never touch billing" % TICKET
KEY_PREFIX = "bvh:directive:"


class FreshTicket(gov_kit.GovCase):
    """No page of ours: the platform still states who the governor is."""

    def project(self):
        body = gov_kit.Roots.project_for([dict(gov_kit.TARGET)])
        body["tracker"]["owner"] = OWNER
        body["tracker"]["kind"] = "jira"
        return body

    def governor_on(self, **over):
        over.setdefault("project", self.project())
        return self.governor(**over)

    def owner_comment(self, governor, body=DIRECTIVE, author=OWNER,
                      comment_id="4001"):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(ifc.Comment(
            comment_id=comment_id, author_id=author,
            at="2026-12-31T00:00:00Z", body=body, key=None))

    def comments_with(self, governor, word=KEY_PREFIX):
        return [row for row in (governor._raw_tracker.comments.get(TICKET)
                                or ())
                if word in str(getattr(row, "key", "") or "")]

    def test_a_directive_on_a_fresh_ticket_is_read_and_written_back(self):
        governor = self.governor_on()
        self.owner_comment(governor)
        one = self.tick(governor)
        rows = governor.register().directives(TICKET)
        self.assertEqual([row["text"] for row in rows], ["never touch billing"],
                         "a fresh ticket's owner directive was not read: %r"
                         % (one.directive_writeback,))
        self.assertEqual([row["code"] for row in one.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], one.dispatch)
        two = self.tick(governor)
        self.assertEqual(len(self.comments_with(governor)), 1,
                         two.directive_writeback)
        self.assertIsNotNone(governor.register().directives(TICKET)[0]
                             ["written_back_at"])
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-1"], two.dispatch)

    def test_an_unreadable_thread_holds_the_ticket_by_name(self):
        governor = self.governor_on()
        tracker = governor._raw_tracker
        original = tracker.read_comments

        def broken(key):
            raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the tracker answered 503")
        tracker.read_comments = broken
        self.addCleanup(setattr, tracker, "read_comments", original)
        one = self.tick(governor)
        self.assertEqual([row["target"] for row in one.dispatch["started"]],
                         [], "an unreadable thread still started the ticket: %r"
                         % (one.dispatch,))
        refused = [row for row in one.dispatch["refused"]
                   if row.get("target") == "t-1"]
        self.assertEqual([row["code"] for row in refused], [ifc.ADAPTER_UNKNOWN],
                         one.dispatch)
        self.assertEqual(governor.register().directives(TICKET), [])
        self.assertEqual(self.comments_with(governor), [])
        # the thread reads again: nothing was recorded from the outage, and the
        # next tick starts the ticket
        tracker.read_comments = original
        two = self.tick(governor)
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-1"], two.dispatch)


if __name__ == "__main__":
    unittest.main()
