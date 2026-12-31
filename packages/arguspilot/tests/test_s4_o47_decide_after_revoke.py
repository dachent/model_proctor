#!/usr/bin/env python3
"""S4-O47 AK-9: a new DECIDE line answers nothing on a grant that no longer stands.

The review's AK-9 (R-4(a)'s residual): after a held grant was settled `active`
and then revoked, an operator's `decide-grant --grant G --grant-state active`
with a **new** (unspent) owner `DECIDE G active` comment and the same reason hit
`except ILLEGAL_TRANSITION:` and answered `{"ok": true, "payload": {"grant":
"G-2", "replay": true, "state": "active"}}` while the grant was `revoked`.

The replay is the answer to a crash between the act and its answer, so it may
answer only while the thing it settled still stands: a revoked grant refuses by
name, and the revocation is not withdrawn by the answer.

Run: python -m unittest test_s4_o47_decide_after_revoke -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_s4_o33_operator_acts as kit  # noqa: E402
# bound here too: the count reader follows a class's bases in the module
# that names the subclass, so `GovCase` must be a name of this file
from test_s4_o33_operator_acts import GovCase  # noqa: E402,F401

GRANT = "G-held-1"
REASON = "the restore held it; the owner settles it"


class Base(kit.Base):
    pass


class NewLineAfterRevoke(Base):
    """AK-9: the answer names the state the grant is in, not the one asked."""

    def test_a_new_active_line_on_a_revoked_grant_is_refused_and_stays_revoked(self):
        governor = self.through_restore([(GRANT, kit.TICKET,
                                         "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        first = self.decide(governor, GRANT, "active", source)
        self.assertTrue(first.get("ok"), first)
        self.assertEqual(governor.register().grant(GRANT).state, "active")
        governor.register().revoke_grant(GRANT, "not wanted",
                                         "jira:comment:900")
        new = self.comment(governor, "DECIDE %s active" % GRANT)
        again = self.decide(governor, GRANT, "active", new, reason=REASON)
        self.assertFalse(again.get("ok"),
                         "a new line answered active on a revoked grant: %r"
                         % (again,))
        self.assertEqual(again.get("code"), "illegal_transition", again)
        self.assertEqual(governor.register().grant(GRANT).state, "revoked",
                         "the answer withdrew the revocation")
        self.assertEqual(len(self.grant_events(governor, GRANT)), 1,
                         "a third decide event was written")

    def test_a_retried_request_of_the_same_line_still_answers_its_act(self):
        governor = self.through_restore([(GRANT, kit.TICKET,
                                         "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        first = self.decide(governor, GRANT, "active", source)
        self.assertTrue(first.get("ok"), first)
        # the same line, the same request: the crash's own replay still answers
        again = self.decide(governor, GRANT, "active", source)
        self.assertTrue(again.get("ok"), again)
        self.assertTrue((again.get("payload") or {}).get("replay"), again)
        self.assertEqual(governor.register().grant(GRANT).state, "active")


if __name__ == "__main__":
    unittest.main()
