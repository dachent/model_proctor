#!/usr/bin/env python3
"""WIRE-D — the owner's land condition, judged from facts the machine reads.

CLO-1/CLO-2 (5.1 rows 2, 5): completeness is decided where the Done ask is made.
The facts are `gov/land_facts.py`'s: for the condition the register's hold names,
the pull request's own `pr_state` through the code host, the newest receipt for
the acceptance item at **the landed tree the base's record keeps** (the record
`gov/at_receipts.py` writes and `hold_eval.facts` reads for the same hold), the
ticket's state in the ledger and the ruling in the register. Only what the hold asks for is read; a fact that cannot
be read is unmet, with its reason.

Through the tick: the ask is sent when the facts hold; an open landing pull
request refuses and names it; a receipt at another head refuses; a condition
naming another repository is not read from this host; a host that is down
refuses and does not crash.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_land.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import land_facts  # noqa: E402
import wiring  # noqa: E402

TICKET = adapter_doubles.TICKET
REPO = "example/assignment"
LANE = "s7a/lane-a"


class Helpers:
    """The pieces a land fact and an ask share; no tests of its own."""

    def hold(self, governor, predicates):
        register = governor.register()
        if not hasattr(register, "place_hold"):
            self.skipTest("this register cannot place a hold")
        register.place_hold(TICKET, "the owner lands it", "github:comment:1",
                            predicates=list(predicates))

    def pr(self, governor, merged=False):
        """A pull request on the governor's own host, merged or open."""
        host = governor._raw_code_host or governor.code_host
        name = "topic-%d" % (len(host.prs) + 1)
        host.create_branch(name, adapter_doubles.HEAD_SHA, "bvh:land-" + name)
        number = host.open_pr(name, adapter_doubles.BASE_REF, "t", "b",
                              "bvh:land-pr-" + name)
        if merged:
            view = host.pr_state(number)
            host.merge(number, view.head_sha, view.base_sha, "m",
                       "bvh:land-merge-" + name)
        return number

    def landed(self, governor, rev, verdict="passed"):
        """The record `gov/at_receipts.py` keeps: the tree that is landed now."""
        import at_receipts
        import ledger as ledger_module
        tree = governor.code_host.tree_of(rev)
        ledger = ledger_module.Ledger(conn=self.conn)
        at_receipts.record_landed(
            ledger, self.conn, REPO, adapter_doubles.BASE_REF, head=rev,
            tree=tree, digest="d-" + rev[:8], verdict=verdict, complete=True,
            at="2026-12-24T10:00:00Z")
        return tree

    def receipt(self, governor, rev):
        """A passed receipt for AT-1 at the tree that revision stands at."""
        import ledger as ledger_module
        import receipt_store
        tree = governor.code_host.tree_of(rev)
        store = receipt_store.ReceiptStore(ledger_module.Ledger(conn=self.conn))
        store.issue(ifc.Receipt(
            receipt_id="R-%s" % rev[:8], ticket_key=TICKET,
            acceptance_item="AT-1", assignment_id="A-1",
            provider_kind="session", provider_id="sid", origin="governor",
            input_hash="in", artifact_hash="art", tree_hash=tree,
            observed_tree_hash=tree, terminal_status="passed",
            verified_tree=tree, issued_by="governor",
            issued_at="2026-12-24T10:00:00Z"))


class Land(Helpers, GovCase):
    """The condition's facts, read from the machine, never handed in."""

    def test_no_condition_sends_the_ask(self):
        governor = self.governor()
        answer = wiring.closure_complete(governor, TICKET)
        self.assertTrue(answer["land"], answer)
        self.assertIsNone(answer["condition"], answer)

    def test_a_merged_pr_at_green_sends_the_ask(self):
        governor = self.governor()
        number = self.pr(governor, merged=True)
        head = governor.code_host.pr_state(number).head_sha
        self.landed(governor, head)
        self.receipt(governor, head)
        self.hold(governor, [
            ifc.HoldPredicate("pr_merged", repo=REPO, pr_number=number),
            ifc.HoldPredicate("at_green", at_id="AT-1")])
        answer = wiring.closure_complete(governor, TICKET)
        self.assertTrue(answer["land"], answer)

    def test_an_open_pr_refuses_and_names_it(self):
        governor = self.governor()
        number = self.pr(governor, merged=False)
        self.receipt(governor, governor.code_host.pr_state(number).head_sha)
        self.hold(governor, [
            ifc.HoldPredicate("pr_merged", repo=REPO, pr_number=number),
            ifc.HoldPredicate("at_green", at_id="AT-1")])
        with self.assertRaises(Exception) as caught:
            wiring.closure_complete(governor, TICKET)
        self.assertEqual(getattr(caught.exception, "code", None),
                         "land_condition_unmet")
        self.assertIn("pr_merged", str(caught.exception))

    def test_a_green_verdict_at_another_head_refuses(self):
        governor = self.governor()
        number = self.pr(governor, merged=True)
        # the record says the merged head is landed; the receipt is at the
        # base's tree, which is no tree the AT is green on
        self.landed(governor, governor.code_host.pr_state(number).head_sha)
        self.receipt(governor, adapter_doubles.BASE_SHA)
        self.hold(governor, [
            ifc.HoldPredicate("pr_merged", repo=REPO, pr_number=number),
            ifc.HoldPredicate("at_green", at_id="AT-1")])
        with self.assertRaises(Exception) as caught:
            wiring.closure_complete(governor, TICKET)
        self.assertIn("at_green", str(caught.exception))
        self.assertIn("no passed receipt names", str(caught.exception))

    def test_a_merge_sha_is_not_a_merge(self):
        """An open pull request may state a test merge; only its state decides."""
        governor = self.governor()
        self.hold(governor, [ifc.HoldPredicate("pr_merged", repo=REPO,
                                               pr_number=5)])

        class TestMerge:
            repo = REPO

            def pr_state(self, number):
                return type("V", (), {"state": "open", "head_sha": "a" * 40,
                                      "merge_sha": "f" * 40})()
        governor._raw_code_host = TestMerge()
        facts, why = land_facts.read(governor, TICKET)
        self.assertIs(facts["pr_merged"][REPO][5], False)
        self.assertTrue(any(one["fact"] == "pr_merged" for one in why), why)

    def test_a_condition_naming_another_repository_is_not_read_here(self):
        governor = self.governor()
        self.hold(governor, [ifc.HoldPredicate("pr_merged",
                                               repo="someone/else", pr_number=1)])
        with self.assertRaises(Exception) as caught:
            wiring.closure_complete(governor, TICKET)
        self.assertIn("pr_merged", str(caught.exception))
        self.assertIn("another repository", str(caught.exception))

    def test_a_host_that_is_down_refuses_and_does_not_crash(self):
        governor = self.governor()
        self.hold(governor, [ifc.HoldPredicate("pr_merged", repo=REPO,
                                               pr_number=99)])

        class Down:
            repo = REPO

            def pr_state(self, number):
                raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                           ifc.ADAPTER_UNKNOWN, "down")
        governor._raw_code_host = Down()
        with self.assertRaises(Exception) as caught:
            wiring.closure_complete(governor, TICKET)
        self.assertIn("pr_merged", str(caught.exception))
        self.assertIn("not readable", str(caught.exception))


class Ask(Helpers, GovCase):
    """The done ask through `dispatch.ask_after_close`, over the land facts."""

    def session(self, governor, branch):
        conn = self.conn
        conn.execute("INSERT OR REPLACE INTO sessions(sid, name, lane) "
                     "VALUES(?,?,?)", ("sid-1", "a session", LANE))
        conn.execute(
            "INSERT OR REPLACE INTO tickets(key, title, state, branch, "
            "opened_at, updated_at) VALUES(?,?,?,?,?,?)",
            (TICKET, "a ticket", "CODING", branch, "2026-12-21T00:00:00",
             "2026-12-21T00:00:00"))
        conn.commit()

    def open_pr_at(self, governor, branch):
        host = governor._raw_code_host or governor.code_host
        # a commit the base does not have: the landing PR may have moved it
        sha = host._new_commit((host.refs[adapter_doubles.BASE_REF],))
        host.create_branch(branch, sha, "bvh:ask-" + branch)
        return host.open_pr(branch, adapter_doubles.BASE_REF, "t", "b",
                            "bvh:ask-pr-" + branch)

    def test_a_merged_landing_pr_sends_the_ask(self):
        governor = self.governor()
        landing = self.pr(governor, merged=True)
        head = governor.code_host.pr_state(landing).head_sha
        self.landed(governor, head)
        self.receipt(governor, head)
        self.session(governor, "s7a/ask-lane")
        self.open_pr_at(governor, "s7a/ask-lane")
        self.hold(governor, [
            ifc.HoldPredicate("pr_merged", repo=REPO, pr_number=landing),
            ifc.HoldPredicate("at_green", at_id="AT-1")])
        answer = dispatch.ask_after_close(governor, "sid-1")
        self.assertEqual(answer["state"], "asked", answer)

    def test_an_open_landing_pr_refuses_and_names_it(self):
        governor = self.governor()
        landing = self.pr(governor, merged=False)
        self.session(governor, "s7a/ask-lane")
        self.open_pr_at(governor, "s7a/ask-lane")
        self.hold(governor, [
            ifc.HoldPredicate("pr_merged", repo=REPO, pr_number=landing)])
        answer = dispatch.ask_after_close(governor, "sid-1")
        self.assertEqual(answer["state"], "refused", answer)
        self.assertIn("pr_merged", answer["detail"])

    def test_a_host_that_is_down_refuses_through_the_tick(self):
        governor = self.governor()
        self.session(governor, "s7a/ask-lane")
        self.hold(governor, [ifc.HoldPredicate("pr_merged", repo=REPO,
                                               pr_number=1)])

        class Down:
            repo = REPO

            def read_head(self, ref):
                raise ifc.InterfaceRefused("CodeHost", "read_head",
                                           ifc.ADAPTER_UNKNOWN, "down")

            def list_prs(self, base_ref):
                raise ifc.InterfaceRefused("CodeHost", "list_prs",
                                           ifc.ADAPTER_UNKNOWN, "down")

            def pr_state(self, number):
                raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                           ifc.ADAPTER_UNKNOWN, "down")
        governor._raw_code_host = Down()
        answer = dispatch.ask_after_close(governor, "sid-1")
        self.assertEqual(answer["state"], "refused", answer)


if __name__ == "__main__":
    unittest.main()
