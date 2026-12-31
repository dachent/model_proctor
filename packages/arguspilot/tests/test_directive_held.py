#!/usr/bin/env python3
"""AUT-3#1 (I-5): one held row per directive, and a DIRECTIVE is never refused.

(a) The write-back's held rows are per directive, not per visible comment: three
owner comments on the ticket (one directive, two prose) and a held lease produce
one `lease_held` row, not three.
(b) A `DIRECTIVE` comment on an item that waits (a hold) is not an answer to the
item: it is the ticket's directive, recorded by its own stage, and the owner
channel neither refuses it as `act_not_for_this_item` nor pages that refusal.

Run: python -m unittest test_directive_held -v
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
DIRECTIVE = "DIRECTIVE %s: keep strict mode" % TICKET


class HeldRows(gov_kit.GovCase):
    """What is held and what is refused, once each."""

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

    def owner_comment(self, governor, body, comment_id):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(ifc.Comment(
            comment_id=comment_id, author_id=OWNER,
            at="2026-12-31T00:00:00Z", body=body, key=None))

    def test_three_comments_one_directive_hold_the_lease_once(self):
        import remote_writes
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor, DIRECTIVE, "7001")
        self.owner_comment(governor, "just a note from the owner", "7002")
        self.owner_comment(governor, "another note", "7003")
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
        held = held_tick.directive_writeback["held"]
        self.assertEqual([row["code"] for row in held], ["lease_held"],
                         "one directive was held once per visible comment: %r"
                         % (held,))

    def test_a_directive_on_a_held_ticket_is_not_refused_as_an_item_act(self):
        import grant_register
        import ledger as ledger_module
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))
        register.place_hold(
            "ticket:" + TICKET, "the owner said to wait before this lands",
            "jira:comment:990", [ifc.HoldPredicate("at_green", at_id="AT-999")])
        # the hold is paged: its own page is the item's floor
        self.tick(governor)
        self.owner_comment(governor, DIRECTIVE, "7101")
        one = self.tick(governor)
        refused = [row for row in (one.owner or {}).get("refused") or ()
                   if str(row.get("comment_id") or "") == "7101"]
        self.assertEqual(refused, [],
                         "the owner's directive was refused as an item act: %r"
                         % (refused,))
        self.assertEqual([row["text"] for row in
                          governor.register().directives(TICKET)],
                         ["keep strict mode"], one.directive_writeback)


if __name__ == "__main__":
    unittest.main()
