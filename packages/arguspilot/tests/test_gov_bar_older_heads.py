#!/usr/bin/env python3
"""AUT-1 R9 / MRG-4 (AD-1): an older head's approval goes on every tick.

An approval of ours stands at one head. When the pull request moves to another
head, whatever stands at the old one is withdrawn **on that tick**, whatever
the verdict says about the present head — a present head that is itself
approved does not leave the older one standing. With it gone, a return to the
old head is a new act: the grant the old act spent does not carry it, and it is
refused (or approved anew on its own merits), never answered `already`.

Both scenes run the shipped `tick.Governor(...).run_tick()` with the real
`GitHubHost` / `BitbucketHost` over `platform_double`, the real `OutboundGate`,
the real `RemoteWriter` and the real `AuthorityRegister`:

  * H1 approved on its grant; a clean H2 (Tier T1, inside the ruling, its own
    receipt) is approved without a grant; back to H1 is refused, no approval;
  * H1 approved on its grant; H2 (the T3 path) approved on its own grant; back
    to H1 is refused, no approval.

The bed is `test_gov_bar_repairs5.Bed`'s shipped start-up and the platform
double's bar world, instantiated the way the LED nodes use `gov_kit`.
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from test_gov_bar_repairs5 import (  # noqa: E402
    BASE_REF, BRANCH, HEAD, MOVE, MOVED_TREE, REPO, TICKET, Bed, plus)

import interfaces as ifc  # noqa: E402

CLEAN = "d" * 40
CLEAN_TREE = "tree-clean"


def world(case, dialect):
    """One bed (the repairs5 bar world) with the host dialect the case names."""
    class Harness(Bed):
        DIALECT = dialect

        def runTest(self):
            pass

    made = Harness()
    made.setUp()
    case.addCleanup(made._tidy)
    return made


def grant_at(bed, grant_id, head, *, expires_seconds=7200,
             source="github:comment:1"):
    """An owner's active grant of the merge of this request at `head`."""
    register = bed.governor_.register()
    scope = "merge:%s#%d@%s" % (REPO, bed.number, head)
    register.record_grant(ifc.Grant(
        grant_id=grant_id, scope=scope, state="pending", source_id=source,
        source_kind="owner_comment",
        expires_at=plus(bed.T0, expires_seconds)))
    register.activate_grant(grant_id, at=bed.T0)
    return register.grant(grant_id)


def issue_tree_receipt(bed, receipt_id, tree):
    """The acceptance receipt the bar's receipt reader asks at `tree`."""
    import ledger as ledger_module
    import receipt_store
    import receipts as receipts_module
    store = receipt_store.ReceiptStore(ledger_module.Ledger(conn=bed.conn))
    return store.issue(ifc.Receipt(
        receipt_id=receipt_id, ticket_key=TICKET,
        acceptance_item=receipts_module.ITEM,
        assignment_id="A-repairs-1", provider_kind="code_host_run",
        provider_id="run-1", origin="code_host_run",
        input_hash="in" * 8, artifact_hash="art" * 8,
        tree_hash=tree, observed_tree_hash=tree, terminal_status="passed",
        verified_tree=tree, issued_by="governor",
        issued_at=bed.T0 + "Z"))


def standing_heads(bed):
    """Our confirmed approvals no later withdrawal at that head supersedes."""
    import approval
    approved, withdrawn = {}, {}
    for one in bed.governor_.writer().intents("CONFIRMED"):
        bar = approval.parse_key(str(getattr(one, "key", "")))
        if bar is None or bar.number != bed.number:
            continue
        book = approved if bar.state == approval.APPROVED else withdrawn
        book[bar.head] = max(book.get(bar.head, 0), bar.occasion)
    return sorted(head for head, occasion in approved.items()
                  if occasion > withdrawn.get(head, 0))


def clean_head(bed):
    """H2 as an ordinary clean push: `src.py` only, Tier T1, green run."""
    state = bed.state
    state.commits[CLEAN] = {
        "tree": CLEAN_TREE,
        "message": "a clean change\nTier: T1\nData: repo_code\nUndo: <=2\n\n"
                   + TICKET,
        "parents": [HEAD]}
    state.trees[CLEAN_TREE] = dict(state.trees["tree-base"])
    state.trees[CLEAN_TREE]["src.py"] = "blob-clean"
    state.blobs["blob-clean"] = b"the clean change\n"
    state.branches[BRANCH] = CLEAN
    state.prs[bed.number] = dict(state.prs[bed.number], head=CLEAN)
    state.runs["run-clean"] = {
        "sha": CLEAN, "status": "completed", "conclusion": "success",
        "started_at": plus(bed.T0, -60) + "Z",
        "jobs": [{"name": "suites", "conclusion": "success"}]}
    return CLEAN


class AnOlderHeadsApprovalGoes(unittest.TestCase):
    """Whatever the present head's verdict, the old head loses its approval."""

    def test_a_clean_h2_is_approved_and_the_revert_is_refused(self):
        # GitHub states a diff per file, so a clean H2 needs no grant. The
        # Bitbucket double's diffstat answers README.md for any changed tree
        # (the platform's fixture shape), so its H2 is the grant scene below.
        for dialect in ("github",):
            with self.subTest(dialect=dialect):
                bed = world(self, dialect)
                grant_at(bed, "G-h1", HEAD)
                first = bed.entry(bed.tick())
                self.assertTrue(first["approved"], first)
                self.assertEqual(bed.approvals(HEAD), [bed.account()], first)
                self.assertEqual(standing_heads(bed), [HEAD], first)
                clean_head(bed)
                issue_tree_receipt(bed, "R-clean", CLEAN_TREE)
                second = bed.entry(bed.tick())
                self.assertTrue(second["approved"], second)
                self.assertEqual([one["state"] for one in
                                  second["stale_revoked"]], ["revoked"],
                                 second)
                self.assertEqual(standing_heads(bed), [CLEAN],
                                 "the older head's approval still stands")
                self.assertEqual(bed.approvals(HEAD), [],
                                 "the older head's approval still stands")
                bed.revert_head()
                third = bed.entry(bed.tick())
                self.assertFalse(third["approved"], third)
                self.assertEqual([one["state"] for one in
                                  third["stale_revoked"]], ["revoked"], third)
                self.assertEqual(standing_heads(bed), [],
                                 "an approval at the head just left still stands")
                self.assertEqual(bed.approvals(HEAD), [],
                                 "the withdrawn approval came back on the spent "
                                 "grant")
                self.assertEqual(bed.approvals(CLEAN), [],
                                 "the head just left kept its approval")

    def test_h2_on_its_own_grant_withdraws_h1_and_the_revert_is_refused(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                bed = world(self, dialect)
                grant_at(bed, "G-h1", HEAD)
                first = bed.entry(bed.tick())
                self.assertTrue(first["approved"], first)
                bed.move_head()
                issue_tree_receipt(bed, "R-moved", MOVED_TREE)
                grant_at(bed, "G-h2", MOVE, source="github:comment:2")
                second = bed.entry(bed.tick())
                self.assertTrue(second["approved"], second)
                self.assertEqual([one["state"] for one in
                                  second["stale_revoked"]], ["revoked"],
                                 second)
                self.assertEqual(standing_heads(bed), [MOVE],
                                 "the older head's approval still stands")
                if dialect == "github":
                    self.assertEqual(bed.approvals(HEAD), [],
                                     "the older head's approval still stands")
                self.assertIsNotNone(bed.grant_row("G-h2").consumed_at,
                                     "H2's own grant was not spent")
                bed.revert_head()
                third = bed.entry(bed.tick())
                self.assertFalse(third["approved"], third)
                self.assertEqual([one["state"] for one in
                                  third["stale_revoked"]], ["revoked"], third)
                self.assertEqual(standing_heads(bed), [],
                                 "an approval at the head just left still stands")
                self.assertEqual(bed.approvals(HEAD), [],
                                 "the withdrawn approval came back on the spent "
                                 "grant")
                if dialect == "github":
                    self.assertEqual(bed.approvals(MOVE), [],
                                     "the head just left kept its approval")


if __name__ == "__main__":
    unittest.main()
