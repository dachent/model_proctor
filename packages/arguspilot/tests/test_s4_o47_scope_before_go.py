#!/usr/bin/env python3
"""S4-O47 AK-5: one comment is one act list, line by line -- SCOPE before GO counts.

The review's AK-5 (W-7's regression): on a hold, `_acts_to_apply` kept only the
last releasing line, so an owner's

    SCOPE PROJ-1: core/**
    GO PROJ-1

silently dropped the SCOPE (the hold released, no ruling written), and

    WITHDRAW SCOPE PROJ-1
    GO PROJ-1

silently dropped the withdrawal (the old scope stayed live).

The lead's rule: one comment is one act list, read line by line in its order;
every line gets exactly one answer -- applied or refused with the reason -- and
nothing is dropped silently. Both nodes run the real `Governor.tick()`.

Run: python -m unittest test_s4_o47_scope_before_go -v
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
import grant_register  # noqa: E402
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

    def refused(self, report, comment_id):
        return [one for one in report.owner.get("refused") or ()
                if str(one.get("comment_id")) == str(comment_id)]


class ScopeThenGo(Base):
    """AK-5: the scope line before GO is applied, and the hold releases once."""

    def test_a_scope_before_go_writes_the_ruling_and_releases_once(self):
        governor = self.build()
        self.place_hold(governor)
        self.tick(governor)                     # the hold's page
        self.comment(governor, "SCOPE %s: core/**\nGO %s" % (TICKET, TICKET),
                     "2301")
        report = self.tick(governor)
        self.assertEqual(self.hold_states(governor), ["released"],
                         report.owner)
        self.assertEqual(self.rulings(governor), ["SCOPE %s: core/**" % TICKET],
                         "the SCOPE before GO was dropped")
        self.assertEqual(self.refused(report, "2301"), [], report.owner)

    def test_a_withdraw_before_go_withdraws_the_scope_and_releases_once(self):
        governor = self.build()
        # the prior scope is the register's own ruling (the owner's earlier
        # comment): this node is about the withdrawal beside the release
        governor.register().record_ruling(ifc.Ruling(
            ruling_id="ruling-prior", kind="scope",
            text="SCOPE %s: docs/**" % TICKET, text_hash="",
            source_id="jira:comment:600", author_kind="owner"))
        self.place_hold(governor)
        self.tick(governor)
        self.comment(governor, "WITHDRAW SCOPE %s\nGO %s" % (TICKET, TICKET),
                     "2303")
        report = self.tick(governor)
        self.assertEqual(self.hold_states(governor), ["released"], report.owner)
        self.assertEqual(self.rulings(governor)[-1],
                         "WITHDRAW SCOPE %s" % TICKET,
                         "the WITHDRAW before GO was dropped")
        self.assertEqual(self.refused(report, "2303"), [], report.owner)

    def test_a_crash_inside_the_comment_leaves_nothing_and_the_second_tick_applies_once(self):
        governor = self.build()
        self.place_hold(governor)
        self.tick(governor)
        self.comment(governor, "SCOPE %s: core/**\nGO %s" % (TICKET, TICKET),
                     "2304")
        original = grant_register.AuthorityRegister.release_hold

        def killed(this, *arguments, **options):
            answer = original(this, *arguments, **options)
            raise KeyboardInterrupt("killed after the release")

        grant_register.AuthorityRegister.release_hold = killed
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.tick(governor)
        finally:
            grant_register.AuthorityRegister.release_hold = original
        self.assertEqual(self.rulings(governor), [],
                         "the crash left the ruling behind")
        self.assertEqual(self.hold_states(governor), ["held"],
                         "the crash left the hold released")
        self.tick(governor)
        self.assertEqual(self.hold_states(governor), ["released"])
        self.assertEqual(self.rulings(governor), ["SCOPE %s: core/**" % TICKET])
        self.tick(governor)
        self.assertEqual(len(self.rulings(governor)), 1,
                         "the second tick applied the comment twice")


if __name__ == "__main__":
    unittest.main()
