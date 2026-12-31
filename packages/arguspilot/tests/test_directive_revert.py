#!/usr/bin/env python3
"""AUT-3#1 (V-2): a line that is current again gets a new row.

The owner edits `rule A` -> `rule B` -> `rule A`. The reverted words are current
again, so they get a new row (a new occurrence of the same comment line), the
`rule B` row is superseded, `current_directives` holds exactly the new `rule A`,
and that is what is written back and carried in the lane's order.

Run: python -m unittest test_directive_revert -v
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
KEY_PREFIX = "bvh:directive:"


class Revert(gov_kit.GovCase):
    """The same comment, edited away from its words and back."""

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

    def owner_comment(self, governor, body, comment_id="3301"):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(ifc.Comment(
            comment_id=comment_id, author_id=OWNER,
            at="2026-12-31T00:00:00Z", body=body, key=None))

    def edit_comment(self, governor, body, comment_id="3301"):
        rows = governor._raw_tracker.comments.get(TICKET) or []
        governor._raw_tracker.comments[TICKET] = [
            ifc.Comment(row.comment_id, row.author_id, row.at, body=body,
                        key=getattr(row, "key", None))
            if str(row.comment_id) == str(comment_id) else row
            for row in rows]

    def written(self, governor):
        return [row for row in (governor._raw_tracker.comments.get(TICKET)
                                or ())
                if KEY_PREFIX in str(getattr(row, "key", "") or "")]

    def test_a_line_edited_back_to_its_earlier_words_is_current_again(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor, "DIRECTIVE %s: rule A" % TICKET)
        one = self.tick(governor)
        self.assertEqual([row["code"] for row in one.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], one.dispatch)
        self.edit_comment(governor, "DIRECTIVE %s: rule B" % TICKET)
        self.tick(governor)                    # records B, supersedes A
        self.edit_comment(governor, "DIRECTIVE %s: rule A" % TICKET)
        three = self.tick(governor)            # A is current again: a new row
        current = governor.register().current_directives(TICKET)
        self.assertEqual([row["text"] for row in current], ["rule A"],
                         "the reverted words are not current: %r"
                         % (three.directive_writeback,))
        rows = governor.register().directives(TICKET)
        self.assertEqual(sorted(row["text"] for row in rows),
                         ["rule A", "rule A", "rule B"], rows)
        # the new occurrence is fresh this tick; the next writes it back
        self.assertEqual(self.written(governor), [], three.directive_writeback)
        four = self.tick(governor)
        written = self.written(governor)
        self.assertEqual(len(written), 1,
                         "the reverted line was not written back: %r"
                         % (four.directive_writeback,))
        self.assertIn("rule A", written[0].body)
        self.assertNotIn("rule B", written[0].body)
        self.assertEqual([row["target"] for row in four.dispatch["started"]],
                         ["t-1"], four.dispatch)
        order = (Path(governor.state) / "orders" / TICKET / "order.md"
                 ).read_text(encoding="utf-8")
        self.assertIn("rule A", order)
        self.assertNotIn("(none recorded for this ticket)", order)


if __name__ == "__main__":
    unittest.main()
