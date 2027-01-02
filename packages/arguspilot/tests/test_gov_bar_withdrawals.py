#!/usr/bin/env python3
"""AUT-1 R9 / MRG-4 R11 (AM-1, AM-2): every approval of a head is withdrawn.

An approval of ours stands at one head, and its withdrawal is a new act there;
the head can be approved again afterwards (a replacement grant after the first
ended, or a head that moved away and back). The ledger's rows are the record:
the approvals and withdrawals of ours at one head, in the order the record
keeps them, and the last confirmed one decides. Reading the two states'
occasions against each other hid every second approval of a head (the review's
AM-1), so the bar kept an approval it had already withdrawn.

And while a withdrawal of an older head is not confirmed, the bar gives no
approval on that request in that tick; the next tick asks the withdrawal again,
first (AM-2). A withdrawal whose reply was lost takes nothing away on the
strength of a guess and posts nothing twice; a store that cannot be read is
held and named.

Every node runs the shipped `tick.Governor(...).run_tick()` with the real
`GitHubHost` / `BitbucketHost` over `platform_double`, the real `OutboundGate`,
the real `RemoteWriter` and the real `AuthorityRegister`. The bed is
`test_gov_bar_repairs5.Bed`, as `test_gov_bar_older_heads` uses it.
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from test_gov_bar_repairs5 import (  # noqa: E402
    HEAD, MOVED_TREE, MOVE, REPO, TICKET, Bed, Blind, plus)

import approval  # noqa: E402
import interfaces as ifc  # noqa: E402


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


def grant_at(bed, grant_id, head, *, expires_at, source="github:comment:1"):
    """An owner's active grant of the merge of this request at `head`."""
    register = bed.governor_.register()
    scope = "merge:%s#%d@%s" % (REPO, bed.number, head)
    register.record_grant(ifc.Grant(
        grant_id=grant_id, scope=scope, state="pending", source_id=source,
        source_kind="owner_comment", expires_at=expires_at))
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
        assignment_id="A-withdrawals-1", provider_kind="code_host_run",
        provider_id="run-1", origin="code_host_run",
        input_hash="in" * 8, artifact_hash="art" * 8,
        tree_hash=tree, observed_tree_hash=tree, terminal_status="passed",
        verified_tree=tree, issued_by="governor",
        issued_at=bed.T0 + "Z"))


def confirmed(bed):
    """Our confirmed intent rows at this request, as (state, head, occasion)."""
    out = []
    for one in bed.governor_.writer().intents("CONFIRMED"):
        bar = approval.parse_key(str(getattr(one, "key", "")))
        if bar is None or bar.number != bed.number:
            continue
        out.append((bar.state, bar.head, bar.occasion))
    return sorted(out)


def carrying(bed, head, key):
    """The platform's objects at `head` that carry `key`."""
    if bed.DIALECT == "github":
        return [one for one in bed.state.checks.get(head, ())
                if key in str((one.get("output") or {}).get("summary") or "")]
    return [one for one in bed.state.statuses.get(head, ())
            if key in str(one.get("description") or "")]


def killed_after(bed, name):
    """The host's act lands, and the process dies before its result is read."""
    original = getattr(bed.host, name)

    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt("killed before the result row")

    setattr(bed.host, name, lost)
    return original


def failing(bed, name):
    """The host refuses the named call until the test puts the original back."""
    original = getattr(bed.host, name)

    def failed(*args, **kwargs):
        raise ifc.InterfaceRefused("CodeHost", name, ifc.ADAPTER_UNKNOWN,
                                   "the transport failed before the write")

    setattr(bed.host, name, failed)
    return original


def pass_settle_window(bed):
    """The open attempts stand past the writer's own settle window."""
    bed.conn.execute("UPDATE remote_write_results SET written_at=? "
                     "WHERE outcome='OUTCOME_UNKNOWN'",
                     ("2000-01-01T00:00:00Z",))
    bed.conn.commit()


def no_sleep(bed):
    """The writer's bounded settle gap is taken at once (the test's own clock)."""
    bed.governor_.writer()._sleep = lambda seconds: None


def open_rows(bed):
    rows = bed.conn.execute(
        "SELECT key, state FROM remote_write_intents WHERE state IN "
        "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')").fetchall()
    return [(str(one["key"]), str(one["state"])) for one in rows]


def row_state(bed, key):
    """The ledger's own state for one intent key, or None."""
    row = bed.conn.execute("SELECT state FROM remote_write_intents WHERE key=?",
                           (key,)).fetchone()
    return None if row is None else str(row["state"])


def withdrawals_in(report, entry):
    """Every withdrawal attempt one tick made: the queue's, then the entry's."""
    out = [str(one.get("state")) for one in
           ((report.bar or {}).get("stale_revoked") or ())]
    out += [one["state"] for one in entry["stale_revoked"]]
    return out


class TheCycle(unittest.TestCase):
    """AM-1: approve, withdraw, approve again, withdraw again, a third time."""

    def test_every_approval_of_a_head_is_withdrawn(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                bed = world(self, dialect)
                grant_at(bed, "G-1", HEAD, expires_at=plus(bed.T0, 3600))
                first = bed.entry(bed.tick())
                self.assertTrue(first["approved"], first)
                self.assertEqual(bed.approvals(HEAD), [bed.account()], first)
                # the first grant ends: the approval it carried is withdrawn
                second = bed.entry(bed.tick(plus(bed.T0, 7200)))
                self.assertFalse(second["approved"], second)
                self.assertEqual([one["state"] for one in
                                  second["stale_revoked"]], ["revoked"], second)
                self.assertEqual(bed.approvals(HEAD), [], second)
                # a replacement grant on the same head: a second approval,
                # which is a new act at that head
                grant_at(bed, "G-2", HEAD, expires_at=plus(bed.T0, 14400),
                         source="github:comment:2")
                third = bed.entry(bed.tick(plus(bed.T0, 10800)))
                self.assertTrue(third["approved"], third)
                self.assertEqual(third["attempt"]["state"], "approved", third)
                self.assertEqual(bed.approvals(HEAD), [bed.account()], third)
                # its own end withdraws it too (the review's AM-1)
                fourth = bed.entry(bed.tick(plus(bed.T0, 18000)))
                self.assertFalse(fourth["approved"], fourth)
                self.assertEqual([one["state"] for one in
                                  fourth["stale_revoked"]], ["revoked"], fourth)
                self.assertEqual(bed.approvals(HEAD), [],
                                 "the second approval of the head was never "
                                 "withdrawn")
                # a third approval, and a head move: the head it leaves goes
                grant_at(bed, "G-3", HEAD, expires_at=plus(bed.T0, 25200),
                         source="github:comment:3")
                fifth = bed.entry(bed.tick(plus(bed.T0, 21600)))
                self.assertTrue(fifth["approved"], fifth)
                self.assertEqual(bed.approvals(HEAD), [bed.account()], fifth)
                bed.move_head()
                issue_tree_receipt(bed, "R-moved", MOVED_TREE)
                sixth = bed.entry(bed.tick(plus(bed.T0, 21600)))
                self.assertFalse(sixth["approved"], sixth)
                self.assertEqual([one["state"] for one in
                                  sixth["stale_revoked"]], ["revoked"], sixth)
                self.assertEqual(bed.approvals(HEAD), [],
                                 "the third approval of the head was never "
                                 "withdrawn")
                self.assertEqual(bed.approvals(MOVE), [],
                                 "the new head was approved with no grant")
                self.assertEqual(confirmed(bed), sorted([
                    (approval.APPROVED, HEAD, 1),
                    (approval.WITHDRAWN, HEAD, 2),
                    (approval.APPROVED, HEAD, 2),
                    (approval.WITHDRAWN, HEAD, 3),
                    (approval.APPROVED, HEAD, 3),
                    (approval.WITHDRAWN, HEAD, 4)]),
                    "the ledger's acts at the head are not the six it made")


class TheCrash(unittest.TestCase):
    """AM-1/AM-2: a lost reply is settled once; a blind store is held."""

    def test_a_withdrawal_whose_reply_was_lost_is_settled_and_never_doubled(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                bed = world(self, dialect)
                no_sleep(bed)
                grant_at(bed, "G-1", HEAD, expires_at=plus(bed.T0, 10800))
                self.assertTrue(bed.entry(bed.tick())["approved"])
                bed.move_head()
                issue_tree_receipt(bed, "R-moved", MOVED_TREE)
                grant_at(bed, "G-2", MOVE, expires_at=plus(bed.T0, 21600),
                         source="github:comment:2")
                # the withdrawal lands on the platform, and the process dies
                # before its result row says so
                original = killed_after(bed, "revoke_approval")
                bed.governor_._clock.set(plus(bed.T0, 600) + "Z")
                with self.assertRaises(KeyboardInterrupt):
                    bed.governor_.run_tick()
                bed.host.revoke_approval = original
                opened = open_rows(bed)
                self.assertEqual(len(opened), 1, opened)
                key = opened[0][0]
                self.assertEqual(approval.parse_key(key).state,
                                 approval.WITHDRAWN, opened)
                self.assertEqual(len(carrying(bed, HEAD, key)), 1,
                                 "the withdrawal did not land where the crash "
                                 "left it")
                self.assertEqual(bed.approvals(MOVE), [],
                                 "an approval was written after the crash")
                # a store that cannot be read is held and named; nothing is
                # sent and nothing is withdrawn
                inner = bed.governor_.writer()
                bed.governor_._writer = Blind(inner)
                bed.governor_._clock.set(plus(bed.T0, 700) + "Z")
                blind = bed.entry(bed.governor_.run_tick())
                self.assertEqual((blind.get("stale_unread") or {}).get("state"),
                                 "unread", blind)
                self.assertEqual((blind.get("stale_unread") or {}).get("code"),
                                 ifc.ADAPTER_UNKNOWN, blind)
                self.assertEqual(blind["stale_revoked"], [], blind)
                self.assertEqual(blind["attempt"]["state"], "refused", blind)
                self.assertIn("intent_unread",
                              [one.get("code") for one in
                               blind["attempt"]["reasons"]], blind)
                self.assertIsNone(bed.grant_row("G-2").consumed_at,
                                  "a blind store spent the grant")
                self.assertEqual(len(carrying(bed, HEAD, key)), 1,
                                 "a blind store sent the withdrawal twice")
                bed.governor_._writer = inner
                # the next tick settles the open withdrawal from the platform's
                # own answer -- nothing twice, and nothing taken on a guess
                pass_settle_window(bed)
                report = bed.tick(plus(bed.T0, 800))
                recovered = bed.entry(report)
                self.assertEqual(row_state(bed, key), "CONFIRMED",
                                 "the open withdrawal was not read back")
                self.assertEqual(recovered["attempt"]["state"], "approved",
                                 recovered)
                self.assertIsNotNone(bed.grant_row("G-2").consumed_at,
                                     "the new head's grant was not spent")
                self.assertEqual(bed.approvals(MOVE), [bed.account()],
                                 recovered)
                self.assertEqual(len(carrying(bed, HEAD, key)), 1,
                                 "the settled withdrawal was posted again")
                # a replacement grant on the head just left: its approval is a
                # new act, and its withdrawal must be one too
                bed.revert_head()
                grant_at(bed, "G-3", HEAD, expires_at=plus(bed.T0, 9600),
                         source="github:comment:3")
                again = bed.entry(bed.tick(plus(bed.T0, 1500)))
                self.assertTrue(again["approved"], again)
                self.assertEqual(again["attempt"]["state"], "approved", again)
                self.assertEqual(bed.approvals(HEAD), [bed.account()], again)
                last = bed.entry(bed.tick(plus(bed.T0, 10800)))
                self.assertFalse(last["approved"], last)
                self.assertEqual([one["state"] for one in
                                  last["stale_revoked"]], ["revoked"], last)
                self.assertEqual(bed.approvals(HEAD), [],
                                 "the approval after the crash was never "
                                 "withdrawn")
                self.assertEqual(confirmed(bed), sorted([
                    (approval.APPROVED, HEAD, 1),
                    (approval.WITHDRAWN, HEAD, 2),
                    (approval.APPROVED, MOVE, 1),
                    (approval.WITHDRAWN, MOVE, 2),
                    (approval.APPROVED, HEAD, 2),
                    (approval.WITHDRAWN, HEAD, 3)]), confirmed(bed))
                self.assertEqual(len(carrying(bed, HEAD,
                                               approval.revoke_key_for(
                                                   bed.number, HEAD) + ":3")),
                                 1, "the second withdrawal was posted twice")


class TheHold(unittest.TestCase):
    """AM-2: no approval while an older head's withdrawal is not confirmed."""

    def test_a_withdrawal_that_fails_once_holds_the_new_head(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                bed = world(self, dialect)
                no_sleep(bed)
                grant_at(bed, "G-1", HEAD, expires_at=plus(bed.T0, 7200))
                self.assertTrue(bed.entry(bed.tick())["approved"])
                bed.move_head()
                issue_tree_receipt(bed, "R-moved", MOVED_TREE)
                grant_at(bed, "G-2", MOVE, expires_at=plus(bed.T0, 21600),
                         source="github:comment:2")
                original = failing(bed, "revoke_approval")
                second = bed.entry(bed.tick(plus(bed.T0, 3600)))
                held = second.get("approval_held") or {}
                self.assertEqual(held.get("state"), "held", second)
                self.assertEqual(held.get("code"), "revoke_failed", second)
                self.assertEqual([one["head"] for one in
                                  held.get("heads") or ()], [HEAD], second)
                self.assertFalse(second["approved"], second)
                self.assertIsNone(second["attempt"],
                                  "an approval was given while an older head's "
                                  "withdrawal was not confirmed")
                self.assertEqual([one["state"] for one in
                                  second["stale_revoked"]], ["revoke_failed"],
                                 second)
                self.assertIsNone(bed.grant_row("G-2").consumed_at,
                                  "the new head's grant was spent while the "
                                  "withdrawal was open")
                if dialect == "github":
                    self.assertEqual(bed.approvals(HEAD), [bed.account()],
                                     "the failed withdrawal took the approval "
                                     "after all")
                    self.assertEqual(bed.approvals(MOVE), [], second)
                # the window passes: the next tick asks the withdrawal again,
                # first (the queue's own retry), and only then the new head
                pass_settle_window(bed)
                bed.host.revoke_approval = original
                report = bed.tick(plus(bed.T0, 3700))
                third = bed.entry(report)
                attempts = withdrawals_in(report, third)
                self.assertIn("revoked", attempts, third)
                self.assertEqual(attempts.count("revoked"), 1,
                                 "the withdrawal landed more than once: %s"
                                 % (attempts,))
                self.assertEqual(third["attempt"]["state"], "approved", third)
                self.assertIsNotNone(bed.grant_row("G-2").consumed_at,
                                     "the new head's grant was not spent")
                self.assertEqual(bed.approvals(MOVE), [bed.account()], third)

    def test_a_withdrawal_that_fails_for_three_ticks_holds_each_time(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                bed = world(self, dialect)
                no_sleep(bed)
                grant_at(bed, "G-1", HEAD, expires_at=plus(bed.T0, 7200))
                self.assertTrue(bed.entry(bed.tick())["approved"])
                bed.move_head()
                issue_tree_receipt(bed, "R-moved", MOVED_TREE)
                grant_at(bed, "G-2", MOVE, expires_at=plus(bed.T0, 21600),
                         source="github:comment:2")
                original = failing(bed, "revoke_approval")
                for second in (3600, 3700, 3800):
                    one = bed.entry(bed.tick(plus(bed.T0, second)))
                    self.assertFalse(one["approved"], one)
                    self.assertIsNone(one["attempt"], one)
                    self.assertEqual((one.get("approval_held") or {}).get(
                        "state"), "held", one)
                    self.assertEqual([row["head"] for row in
                                      (one["approval_held"].get("heads")
                                       or ())], [HEAD], one)
                    self.assertIsNone(bed.grant_row("G-2").consumed_at,
                                      "the grant was spent on tick %s" % second)
                pass_settle_window(bed)
                bed.host.revoke_approval = original
                report = bed.tick(plus(bed.T0, 3900))
                last = bed.entry(report)
                attempts = withdrawals_in(report, last)
                self.assertIn("revoked", attempts, last)
                self.assertEqual(attempts.count("revoked"), 1, last)
                self.assertEqual(last["attempt"]["state"], "approved", last)
                self.assertIsNotNone(bed.grant_row("G-2").consumed_at,
                                     "the withdrawal landed and the grant was "
                                     "not spent")
                self.assertEqual(bed.approvals(MOVE), [bed.account()], last)
                if dialect == "github":
                    self.assertEqual(bed.approvals(HEAD), [], last)


if __name__ == "__main__":
    unittest.main()
