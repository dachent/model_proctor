#!/usr/bin/env python3
"""S4-O47 AK-8: SCOPE is read from its own floor, hold or no hold.

The review's AK-8 (W-3(c) residual): a `SCOPE` comment posted on a watched
ticket **before** a hold is placed on it was hidden by the hold's floor --
`_scope_reader_covers` treated an open hold on `PROJ-1` as covering
`scope:PROJ-1`, so no `scope:<ticket>` reader existed and the hold's own page
(placed later) was the only floor read from.

The lead's rule: SCOPE is read from its own floor. The `scope:<ticket>` item
reads the ticket's thread from its first comment, always; a hold reads its own
thread from its own page and cannot hide a line written before it.

Run: python -m unittest test_s4_o47_scope_floor -v
"""
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"


def after_now():
    return (datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def build(self, **over):
        over.setdefault("project", self.project())
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        return governor

    def place_hold(self, governor, ticket=TICKET):
        governor.register().place_hold(
            ticket, "wait for the owner", "jira:comment:500",
            [ifc.HoldPredicate("at_green", at_id="AT-1")])

    def comment(self, governor, body, comment_id, author=OWNER, ticket=TICKET):
        governor._raw_tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), author, after_now(), body=body,
                        key=ticket))

    def hold_states(self, governor, scope=TICKET):
        return [one.state for one in governor.register().holds(scope=scope)]

    def rulings(self, governor, kind="scope"):
        return [row["text"] for row in governor.store().connection().execute(
            "SELECT text FROM rulings WHERE kind=? ORDER BY rowid", (kind,))]


class BeforeTheHoldPage(Base):
    """AK-8: the scope line written before the hold's page is still read."""

    def test_a_scope_before_the_holds_page_is_read_by_its_own_floor(self):
        governor = self.build()
        self.place_hold(governor)
        self.comment(governor, "SCOPE %s: docs/**" % TICKET, "7001")
        first = self.tick(governor)
        self.assertTrue([one for one in first.owner.get("paged") or ()
                         if one.get("item", "").startswith("hold:")],
                        first.owner)
        self.assertEqual(self.rulings(governor), ["SCOPE %s: docs/**" % TICKET],
                         "the scope before the hold's page was hidden")
        second = self.tick(governor)
        self.assertEqual(self.rulings(governor), ["SCOPE %s: docs/**" % TICKET],
                         "the scope was written twice")
        self.assertEqual(self.hold_states(governor), ["held"],
                         "a line written before the hold released it")
        self.assertEqual(second.owner.get("refused"), [], second.owner)


if __name__ == "__main__":
    unittest.main()
