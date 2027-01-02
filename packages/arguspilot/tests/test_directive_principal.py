#!/usr/bin/env python3
"""AUT-3#1 (V-3): a failed "who am I" is not remembered.

The shipped Jira port asks the platform once and caches the answer per process.
A transient 503 is not an answer: it is not cached, so the next tick asks again
and the ticket starts once the platform answers — in the same governor process.

Run: python -m unittest test_directive_principal -v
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


class PortOverFake:
    """The real Jira port's principal cache, over the kit's fake tracker reads."""

    def __init__(self, inner):
        import jira_adapter
        self._inner = inner
        self.port = jira_adapter.JiraTrackerAdapter(
            site="https://acme.atlassian.net",
            account="harness-bot@example.invalid",
            credential=lambda: "token")
        self.port._principal_cache = None
        self.fail = True

        def myself():
            if self.fail:
                raise RuntimeError("the platform answered 503")
            return {"accountId": "gov-bot"}
        self.port._myself = myself

    def principal_account(self):
        return self.port.principal_account()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class FailedPrincipal(gov_kit.GovCase):
    """One 503 on /myself, then the platform recovers."""

    def project(self):
        body = gov_kit.Roots.project_for([dict(gov_kit.TARGET)])
        body["tracker"]["owner"] = OWNER
        body["tracker"]["kind"] = "jira"
        return body

    def governor_on(self, **over):
        over.setdefault("project", self.project())
        over.setdefault("page_ticket", "OPS-1")
        governor = self.governor(**over)
        governor._raw_tracker.tickets.setdefault(
            "OPS-1", ifc.TicketView("OPS-1", "In Progress", 0,
                                    title="the ops page"))
        return governor

    def owner_comment(self, governor, comment_id="4101"):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(ifc.Comment(
            comment_id=comment_id, author_id=OWNER,
            at="2026-12-31T00:00:00Z", body=DIRECTIVE, key=None))

    def written(self, governor):
        return [row for row in (governor._raw_tracker.comments.get(TICKET)
                                or ())
                if KEY_PREFIX in str(getattr(row, "key", "") or "")]

    def test_a_failed_who_am_i_is_asked_again_and_the_ticket_starts(self):
        governor = self.governor_on()
        proxy = PortOverFake(governor._raw_tracker)
        governor._raw_tracker = proxy
        self.owner_comment(governor)
        one = self.tick(governor)
        self.assertEqual([row["target"] for row in one.dispatch["started"]],
                         [], one.dispatch)
        self.assertEqual(governor.register().directives(TICKET), [],
                         "a directive was recorded from a failed account read")
        # the platform recovers; this same governor process asks again
        proxy.fail = False
        two = self.tick(governor)
        self.assertEqual([row["text"] for row in
                          governor.register().directives(TICKET)],
                         ["use the shared scanner"],
                         "the failed answer was remembered: %r"
                         % (two.directive_writeback,))
        self.assertEqual([row["target"] for row in two.dispatch["started"]],
                         [], two.dispatch)
        three = self.tick(governor)
        self.assertEqual(len(self.written(governor)), 1, three.directive_writeback)
        self.assertEqual([row["target"] for row in three.dispatch["started"]],
                         ["t-1"], three.dispatch)


if __name__ == "__main__":
    unittest.main()
