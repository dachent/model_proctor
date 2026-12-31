#!/usr/bin/env python3
"""AUT-3#1 (V-1): a ruling recorded after a restore carries its own created_at.

A restored store makes `record_ruling` refuse a ruling with no `created_at`: the
act must carry the time it was made, or it could pass for an approval that
predates the restore. The directive stage records the owner's line with the
tick's own stamp, so a directive after a real `backup.restore` is recorded,
written back, and starts.

Run: python -m unittest test_directive_restore -v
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
DIRECTIVE = "DIRECTIVE %s: post-restore rule" % TICKET
KEY_PREFIX = "bvh:directive:"


class PostRestore(gov_kit.GovCase):
    """One real backup/restore, then the owner's line."""

    def project(self):
        body = gov_kit.Roots.project_for([dict(gov_kit.TARGET)])
        body["tracker"]["owner"] = OWNER
        body["tracker"]["kind"] = "jira"
        return body

    def restored(self):
        """Take a backup, restore it over the store, reopen (the shipped calls)."""
        import backup
        import ledger as ledger_module
        store = ledger_module.Ledger(conn=self.conn)
        path = self.roots.tmp / "backup-1.db"
        backup.take(store, path, at="2026-12-31T00:00:00")
        self.conn.close()
        backup.restore(path, self.roots.db, at="2026-12-31T00:05:00",
                       replace=True, drill_id="drill-clean-1")
        self.conn = self.roots.migrated_store()

    def accept_restore(self, governor):
        """The owner sets the restored history aside (the shipped anchor acts)."""
        import anchor
        tracker = governor._raw_tracker
        tracker.author = "gov-bot"
        issue = "OPS-ANCHOR"
        tracker.tickets.setdefault(
            issue, ifc.TicketView(issue, "In Progress", 0, title="the anchor"))
        post = anchor.post(governor.store(), tracker, issue,
                           at="2026-12-31T00:10:00", author="gov-bot")
        anchor.accept_restored(governor.store(), post, "the-owner",
                               "the drill restored an older copy",
                               at="2026-12-31T00:11:00")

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
            comment_id="9001", author_id=OWNER, at="2026-12-31T10:00:00Z",
            body=DIRECTIVE, key=None))

    def comments_with(self, governor, word=KEY_PREFIX):
        return [row for row in (governor._raw_tracker.comments.get(TICKET)
                                or ())
                if word in str(getattr(row, "key", "") or "")]

    def test_a_directive_after_a_restore_is_recorded_and_written_back(self):
        self.restored()
        governor = self.governor_on()
        self.accept_restore(governor)
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        one = self.tick(governor)
        rows = governor.register().directives(TICKET)
        self.assertEqual([row["text"] for row in rows], ["post-restore rule"],
                         "a post-restore directive was not recorded: %r"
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


if __name__ == "__main__":
    unittest.main()
