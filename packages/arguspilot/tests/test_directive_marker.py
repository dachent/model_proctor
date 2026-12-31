#!/usr/bin/env python3
"""AUT-3#1 (V-5): the marker in an owner's text says nothing.

Ours is what our own account wrote (by its comment id, or by the account the
platform states). An owner's comment whose words mention `bvh:` is still the
owner's: it is read, recorded, written back, and starts the ticket.

Run: python -m unittest test_directive_marker -v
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
DIRECTIVE = "DIRECTIVE %s: keep bvh:directive key intact" % TICKET
KEY_PREFIX = "bvh:directive:"


class OwnerMentionsTheMarker(gov_kit.GovCase):
    """The owner's own words carry the governor's marker."""

    def project(self):
        body = gov_kit.Roots.project_for([dict(gov_kit.TARGET)])
        body["tracker"]["owner"] = OWNER
        body["tracker"]["kind"] = "jira"
        return body

    def governor_on(self, **over):
        over.setdefault("project", self.project())
        return self.governor(**over)

    def owner_channel_ready(self, governor):
        import pages as pages_module
        governor._raw_tracker.author = "gov-bot"
        pages_module.page(governor.store(), governor.store().connection(),
                          governor.writer(), governor.tracker,
                          ticket=TICKET, key="bvh:test-page:1", code="note",
                          text="a page of ours on the ticket")

    def owner_comment(self, governor):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(ifc.Comment(
            comment_id="8006", author_id=OWNER, at="2026-12-31T00:00:00Z",
            body=DIRECTIVE, key=None))

    def written(self, governor):
        return [row for row in (governor._raw_tracker.comments.get(TICKET)
                                or ())
                if KEY_PREFIX in str(getattr(row, "key", "") or "")]

    def test_an_owner_comment_that_mentions_bvh_is_still_read(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        one = self.tick(governor)
        rows = governor.register().directives(TICKET)
        self.assertEqual([row["text"] for row in rows],
                         ["keep bvh:directive key intact"],
                         "an owner comment with the marker was dropped: %r"
                         % (one.directive_writeback,))
        self.assertEqual([row["code"] for row in one.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], one.dispatch)
        two = self.tick(governor)
        self.assertEqual(len(self.written(governor)), 1, two.directive_writeback)
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-1"], two.dispatch)


if __name__ == "__main__":
    unittest.main()
