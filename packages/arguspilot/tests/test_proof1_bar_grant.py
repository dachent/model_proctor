#!/usr/bin/env python3
"""AUT-1#2 (R9) at the hook's own two acts: the named merge is admitted by a
scoped, unexpired grant, sent once, and the same grant passes no second merge.

The audit (recut rc-1) found the Done path and the register each tested apart and
the hook's own admission -- the grant read before the approval, and the spend
before the send -- never exercised: a cut that drops the live exception from the
reader left both named tests green.

So here the bar's verdict is read with the register in hand (`bar_evaluator`, the
function `gov/bar_hook.py` calls) and the approval is written through
`bar.approval.approve_one` (what the hook calls with that grant): the named merge
is approved and sent once, its grant is spent for that act, the same grant passes
no other head, and a grant whose expiry has passed passes nothing.

Red when the register's live exception is not read, when a spent grant carries a
second merge, or when an expired grant carries one.
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import bar_paths  # noqa: E402

if str(bar_paths.REPO / "core") not in sys.path:
    sys.path.insert(0, str(bar_paths.REPO / "core"))
if str(bar_paths.PKG) not in sys.path:
    sys.path.insert(0, str(bar_paths.PKG))
if str(bar_paths.BAR) not in sys.path:
    sys.path.insert(0, str(bar_paths.BAR))

import interfaces as ifc  # noqa: E402

NOW = "2032-02-02T00:00:00"
FUTURE = "2099-01-01T00:00:00"
PAST = "2000-01-01T00:00:00"
OTHER_HEAD = "b" * 40
PATH = "core/state_schema.py"


class Merge(unittest.TestCase):
    """One approval bed, one register, one grant -- the hook's own inputs."""

    def setUp(self):
        import test_bar_approval
        self.bed = test_bar_approval.Bed(self)
        import contract_suite
        import grant_register
        import ledger as ledger_module
        store = ledger_module.Ledger.open(self.bed.db)
        self.addCleanup(store.close)
        contract_suite.seed(store)
        self.register = grant_register.AuthorityRegister(store,
                                                         clock=lambda: NOW)
        self.repo = __import__("test_bar_approval").fake.REPO
        self.base = __import__("test_bar_approval").fake.BASE_REF

    def read(self):
        """The bed's own read, with the bar's one refused reason: an unruled path."""
        import refusal
        read = self.bed.read()
        reasons = (refusal.make("paths_unruled", PATH,
                                "a T3 path no owner's ruling names"),)
        return read._replace(reasons=reasons)

    def cfg(self, register=True, **over):
        import inventory
        body = {
            "inventory": inventory.read(self.bed.host, self.base),
            "agent_accounts": ("agent-bot",), "owner_accounts": ("owner-acct",),
            "governor_accounts": ("governor",), "accounts_given": True,
            "contains": True, "diff_paths": (), "texts": (), "receipts": (),
            "check_authors": {}, "rulings": (),
            "repository": self.repo, "bases": (self.base,),
        }
        if register:
            body["grant_register"] = self.register
        body.update(over)
        return body

    def grant(self, expires=FUTURE, head=None):
        head = head or self.bed.read().pr.head_sha
        import bar_evaluator
        scope = bar_evaluator.merge_scope(
            self.repo, type("Pr", (), {"number": self.bed.number,
                                       "head_sha": head})())
        return self.register.record_grant(ifc.Grant(
            grant_id="G-merge", scope=scope, state="active",
            source_id="github:comment:1", source_kind="owner_comment",
            expires_at=expires))

    def approve(self, read, verdict):
        import approval
        return approval.approve_one(
            self.bed.gated, read, verdict, writer=self.bed.writer,
            outcome_path=self.bed.outcome, settle=30,
            grant_register=self.register, bases=(self.base,))

    def test_the_named_merge_is_approved_with_its_grant_and_sent_once(self):
        """Red: the hook's reader does not carry the register's live exception."""
        import bar_evaluator
        grant = self.grant()
        read = self.read()
        # the control: with no register the same read is refused by that reason
        without = bar_evaluator.evaluate(read, self.cfg(register=False))
        self.assertFalse(without.approved, without.text())
        self.assertEqual(without.codes, ["paths_unruled"], without.as_dict())
        # with the grant in hand the same read is approved, and names the grant
        one = bar_evaluator.evaluate(read, self.cfg())
        self.assertTrue(one.approved, one.text())
        self.assertEqual((one.grant or {}).get("grant_id"), grant.grant_id,
                         one.as_dict())
        outcome = self.approve(read, one)
        self.assertTrue(outcome.wrote, outcome.as_dict())
        held = self.register.grant(grant.grant_id)
        self.assertIsNotNone(held.consumed_at, outcome.as_dict())
        self.assertEqual(held.action_id, outcome.key)
        # one approval was sent, and it names the head
        self.assertEqual([one_[1] for one_ in self.bed.host.writes
                          if one_[0] == "approve"], [self.bed.number])

    def test_the_grant_names_one_head_and_no_other(self):
        """Red: a live grant for one head carries the merge at another head."""
        import bar_evaluator
        import dataclasses
        self.grant()
        other = self.read()
        other = other._replace(pr=dataclasses.replace(other.pr,
                                                      head_sha=OTHER_HEAD))
        one = bar_evaluator.evaluate(other, self.cfg())
        self.assertFalse(one.approved, one.text())
        self.assertEqual(one.codes, ["paths_unruled"], one.as_dict())

    def test_a_spent_grant_carries_no_further_merge_at_that_head(self):
        """Red: the grant the approval was spent on carries the head again."""
        import bar_evaluator
        grant = self.grant()
        read = self.read()
        one = bar_evaluator.evaluate(read, self.cfg())
        self.assertTrue(one.approved, one.text())
        self.approve(read, one)
        self.assertIsNotNone(self.register.grant(grant.grant_id).consumed_at,
                             "the grant was not spent by the approval")
        again = bar_evaluator.evaluate(read, self.cfg())
        self.assertFalse(again.approved, again.text())
        self.assertEqual(again.codes, ["paths_unruled"], again.as_dict())
        # and nothing is sent a second time for the same act
        second = self.approve(read, one)
        self.assertFalse(second.wrote, second.as_dict())

    def test_an_expired_grant_passes_no_merge(self):
        """Red: an expiry that has passed still carries the merge."""
        import bar_evaluator
        self.grant(expires=PAST)
        one = bar_evaluator.evaluate(self.read(), self.cfg())
        self.assertFalse(one.approved, one.text())
        self.assertEqual(one.codes, ["paths_unruled"], one.as_dict())


if __name__ == "__main__":
    unittest.main()
