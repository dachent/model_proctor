#!/usr/bin/env python3
"""AUT-3#1: the owner's directive is written back to the ticket before a start.

The owner writes one directive line on the ticket. The shipped tick records it as
a directive row, writes it back to the ticket through the one remote writer (one
comment, the natural key `bvh:directive:<id>`, so a crash and a second tick add
nothing), marks it, and the **next** tick starts the ticket. An agent's comment in
the same form makes no directive.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_directive_writeback.py"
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
KEY_PREFIX = "bvh:directive:"


class DirectiveWriteBack(gov_kit.GovCase):
    """The owner's one line, the tick's one write-back, the next tick's start."""

    def project(self):
        body = gov_kit.Roots.project_for([dict(gov_kit.TARGET)])
        body["tracker"]["owner"] = OWNER
        # the owner channel exists on the three real trackers only; the
        # fixture family answers as Jira here (the same adapter methods)
        body["tracker"]["kind"] = "jira"
        return body

    def governor_on(self, **over):
        over.setdefault("project", self.project())
        return self.governor(**over)

    def owner_channel_ready(self, governor):
        """One page of ours on the ticket: the platform's own word for our account.

        The owner channel takes no owner act under an account it cannot read
        (`owner_account_unknown`); a page the governor wrote, read back with its
        author, is how the platform states it. Our posts go as `gov-bot`.
        """
        import pages as pages_module
        governor._raw_tracker.author = "gov-bot"
        pages_module.page(governor.store(), governor.store().connection(),
                          governor.writer(), governor.tracker,
                          ticket=TICKET, key="bvh:test-page:1", code="note",
                          text="a page of ours on the ticket")

    def owner_comment(self, governor, body=DIRECTIVE, author=OWNER,
                      comment_id="3001"):
        tracker = governor._raw_tracker
        tracker.comments.setdefault(TICKET, []).append(ifc.Comment(
            comment_id=comment_id, author_id=author,
            at="2026-12-31T00:00:00Z", body=body, key=None))

    def comments_with(self, governor, word):
        return [row for row in (governor._raw_tracker.comments.get(TICKET)
                                or ())
                if word in str(getattr(row, "key", "") or "")]

    def test_the_owner_s_directive_is_written_back_and_the_next_tick_starts(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        before = len(governor._raw_tracker.comments.get(TICKET) or ())
        one = self.tick(governor)
        # this tick's dispatch still names the unwritten directive
        refused = [row for row in one.dispatch["refused"]
                   if row.get("target") == "t-1"]
        self.assertEqual([row["code"] for row in refused], ["directive_unwritten"],
                         one.dispatch)
        # the row, the one comment, the mark
        directives = governor.register().directives(TICKET)
        self.assertEqual(len(directives), 1, directives)
        self.assertEqual(directives[0]["text"], DIRECTIVE.split(": ", 1)[1])
        self.assertIsNone(directives[0]["written_back_at"],
                          "the tick that first saw it wrote it back as well")
        self.assertEqual(len(governor._raw_tracker.comments.get(TICKET) or ()),
                         before + 1, "a page for the refusal, nothing else")
        # the next tick: the write-back, the mark, and the ticket starts
        two = self.tick(governor)
        written = self.comments_with(governor, KEY_PREFIX)
        self.assertEqual(len(written), 1, "one comment, not %d" % len(written))
        marked = governor.register().directives(TICKET)
        self.assertEqual(len(marked), 1)
        self.assertIsNotNone(marked[0]["written_back_at"],
                             "the directive was not marked written back")
        self.assertEqual([target["target"] for target in two.dispatch["started"]],
                         ["t-1"], two.dispatch)
        # and a third tick still adds neither a directive nor a comment
        three = self.tick(governor)
        self.assertEqual(len(self.comments_with(governor, KEY_PREFIX)), 1)
        self.assertEqual(len(governor.register().directives(TICKET)), 1)
        # the ticket is already running: a third tick neither starts nor
        # refuses it for an unwritten directive
        self.assertEqual([row for row in three.dispatch["refused"]
                          if row.get("target") == "t-1"], [], three.dispatch)

    def test_a_second_tick_after_the_write_before_the_mark_adds_nothing(self):
        # the crash the natural key answers: the comment stands, the mark did not
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        writer = governor.writer()
        register = governor.register()
        one = self.tick(governor)
        fresh = register.directives(TICKET)[0]
        # the crash: the write-back's comment stood, the mark did not
        writer.send(
            governor.tracker,
            lambda tracked, intent_key: tracked.comment(
                TICKET, fresh["text"], intent_key),
            kind="comment", target=TICKET, body=fresh["text"],
            key=KEY_PREFIX + fresh["id"], ticket_key=TICKET)
        before = len(self.comments_with(governor, KEY_PREFIX))
        self.assertEqual(before, 1)
        # the next tick: the key is looked up, nothing second is sent, and the
        # row is marked from the stored result
        two = self.tick(governor)
        written = self.comments_with(governor, KEY_PREFIX)
        self.assertEqual(len(written), 1,
                         "a crashed write-back was written twice: %r" % (written,))
        self.assertIsNotNone(register.directives(TICKET)[0]["written_back_at"])
        self.assertEqual([target["target"] for target in two.dispatch["started"]],
                         ["t-1"], two.dispatch)

    def test_a_refused_writer_holds_the_directive_by_name_and_the_gate_keeps_refusing(self):
        # the shipped writer refuses while another lane holds the repo's lease
        import remote_writes
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        one = self.tick(governor)
        self.assertEqual([row["code"] for row in one.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], one.dispatch)
        other = remote_writes.RemoteWriter(
            governor.db, lane="elsewhere", policy=governor.page_policy,
            repo=governor.repo, gate=governor.gate(),
            owner_account=governor.owner_account())
        self.addCleanup(other.close)
        with other.holding(120):
            held_tick = self.tick(governor)
        codes = [row.get("code") for row in held_tick.directive_writeback["held"]]
        self.assertEqual(codes, ["lease_held"], held_tick.directive_writeback)
        self.assertEqual(self.comments_with(governor, KEY_PREFIX), [],
                         "a refused write left a comment behind")
        self.assertIsNone(governor.register().directives(TICKET)[0]
                          ["written_back_at"])
        # the gate still refuses by name while the directive is unwritten:
        # AUT-3's own answer, not a silent wait
        self.assertIn("directive_unwritten",
                      [row["code"] for row in held_tick.dispatch["refused"]],
                      held_tick.dispatch)
        # the lease ends and the next tick writes it back and starts the ticket
        after = self.tick(governor)
        self.assertEqual(len(self.comments_with(governor, KEY_PREFIX)), 1)
        self.assertIsNotNone(governor.register().directives(TICKET)[0]
                             ["written_back_at"])
        self.assertEqual([target["target"] for target in after.dispatch["started"]],
                         ["t-1"], after.dispatch)

    def test_an_agent_s_comment_makes_no_directive(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor, author="agent-bot", comment_id="3002")
        one = self.tick(governor)
        self.assertEqual(governor.register().directives(TICKET), [])
        self.assertEqual(self.comments_with(governor, KEY_PREFIX), [])
        self.assertEqual([target["target"] for target in one.dispatch["started"]],
                         ["t-1"], one.dispatch)


if __name__ == "__main__":
    unittest.main()
