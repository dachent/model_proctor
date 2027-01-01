#!/usr/bin/env python3
"""AUT-3#1 / I-6: the lane's own order carries the owner's directives.

A directive written back before the start is worth nothing to the lane unless the
order it starts on says it. The order lists every current (written-back)
directive of the ticket by its id and its words.

Run: python -m unittest test_directive_order -v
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
DIRECTIVE = "DIRECTIVE %s: use the shared scanner" % TICKET


class DirectiveInTheOrder(gov_kit.GovCase):
    """The started lane reads the owner's words in order.md."""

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
            comment_id="6001", author_id=OWNER, at="2026-12-31T00:00:00Z",
            body=DIRECTIVE, key=None))

    def test_the_started_lane_s_order_carries_the_owner_s_directive(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        self.tick(governor)                    # records it; refuses the start
        two = self.tick(governor)              # writes it back, starts
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         ["t-1"], two.dispatch)
        row = governor.register().directives(TICKET)[0]
        order = (Path(governor.state) / "orders" / TICKET / "order.md"
                 ).read_text(encoding="utf-8")
        self.assertIn("use the shared scanner", order,
                      "the lane's order does not carry the owner's directive")
        self.assertIn(row["id"], order,
                      "the lane's order does not name the directive row")


if __name__ == "__main__":
    unittest.main()
