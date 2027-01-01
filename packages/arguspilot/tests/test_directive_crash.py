#!/usr/bin/env python3
"""AUT-3#1 (I-3): a crash inside the record step holds the ticket, named.

A failure between `record_ruling` and `record_directive` is swallowed neither by
the stage nor by the dispatch: the ticket does not start on that tick, the
ruling is not recorded twice on the next, and once the directive is recorded and
written back the ticket starts.

Run: python -m unittest test_directive_crash -v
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
DIRECTIVE = "DIRECTIVE %s: keep the ledger append-only" % TICKET
KEY_PREFIX = "bvh:directive:"


class CrashInTheRecordStep(gov_kit.GovCase):
    """The ruling commits, the row does not: nothing starts on that tick."""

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
            comment_id="5001", author_id=OWNER, at="2026-12-31T00:00:00Z",
            body=DIRECTIVE, key=None))

    def comments_with(self, governor):
        return [row for row in (governor._raw_tracker.comments.get(TICKET)
                                or ())
                if KEY_PREFIX in str(getattr(row, "key", "") or "")]

    def test_a_crash_between_the_ruling_and_the_row_does_not_start_the_ticket(self):
        governor = self.governor_on()
        self.owner_channel_ready(governor)
        self.owner_comment(governor)
        register = governor.register()
        original = register.record_directive

        def crash(*args, **kwargs):
            raise RuntimeError("simulated crash after record_ruling")
        register.record_directive = crash
        try:
            one = self.tick(governor)
        finally:
            register.record_directive = original
        self.assertEqual([row["target"] for row in one.dispatch["started"]],
                         [], "a crashed record still started the ticket: %r"
                         % (one.dispatch,))
        refused = [row for row in one.dispatch["refused"]
                   if row.get("target") == "t-1"]
        self.assertEqual([row["code"] for row in refused], [ifc.ADAPTER_UNKNOWN],
                         (one.dispatch, one.directive_writeback))
        self.assertEqual(governor.register().directives(TICKET), [],
                         "the crash left a directive row behind")
        self.assertEqual(self.comments_with(governor), [])
        # the next tick records it (the ruling is not recorded twice) and still
        # refuses the start by the register's own rule
        two = self.tick(governor)
        rulings = governor.store().connection().execute(
            "SELECT COUNT(*) FROM rulings WHERE kind='directive'").fetchone()[0]
        self.assertEqual(rulings, 1, "the crash's ruling was recorded twice")
        self.assertEqual([row["code"] for row in two.dispatch["refused"]
                          if row.get("target") == "t-1"],
                         ["directive_unwritten"], two.dispatch)
        # the write-back, the mark, the start
        three = self.tick(governor)
        self.assertEqual(len(self.comments_with(governor)), 1)
        self.assertIsNotNone(governor.register().directives(TICKET)[0]
                             ["written_back_at"])
        self.assertEqual([row["target"] for row in three.dispatch["started"]],
                         ["t-1"], three.dispatch)


if __name__ == "__main__":
    unittest.main()
