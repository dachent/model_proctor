"""COU-2's round record at the plan gate: a generated plan is not published blind.

Before a *harness-authored* plan is dispatched the governor asks the corridor's own
record: is there a round for this plan, is it bound to this exact digest, and does
it still say what it said (the row is compared with the ledger event written with
it). A missing record, a record for another digest, an edited one, or a round that
did not pass: no start, and one page for the ticket and digest — never a loop.

An owner-authored plan takes no plan council (PLN-2), so it starts as it is.
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET
OTHER_DIGEST = "b" * 64


class Generated(GovCase):
    def harness_plan(self, governor, body=kit.PLAN):
        """A harness-authored plan at the home, endorsed by the owner's own line."""
        import plan_home
        store = governor.store()
        conn = self.conn
        digest = plan_home.digest_of(body)
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (TICKET,)).fetchone() is None:
            store.create_ticket(conn, TICKET, "the fixture ticket", at="")
        tracker = governor._raw_tracker
        tracker.plans[TICKET] = ifc.PlanView("comment:1", digest, "v1", body)
        tracker.comments[TICKET] = [
            ifc.Comment(comment_id="1", author_id="acct-owner",
                        at="2026-12-23T00:00:00", body=body),
            ifc.Comment(comment_id="2", author_id="acct-owner",
                        at="2026-12-23T00:00:01",
                        body="PLAN %s %s" % (TICKET, digest))]
        store.record_plan(conn, "plan-%s" % digest[:8], TICKET, "comment:1",
                          digest, state="PUBLISHED", digest_source="harness",
                          at="2026-12-23T00:00:00")
        # the owner's own act, the line that is the go for a generated plan
        import grant_register
        grant_register.AuthorityRegister(store).record_ruling(ifc.Ruling(
            ruling_id="ruling-%s" % digest[:8], kind="directive",
            text="PLAN %s %s" % (TICKET, digest),
            text_hash=__import__("hashlib").sha256(
                ("PLAN %s %s" % (TICKET, digest)).encode()).hexdigest(),
            source_id="github:comment:2", author_kind="owner"))
        plan_home.record_current(store, conn, TICKET, digest=digest,
                                 locator="comment:1", version="v1",
                                 author_source="harness", cause="drafted",
                                 at="2026-12-23T00:00:00")
        return digest, "plan-%s" % digest[:8]

    def round(self, governor, plan_id, digest, *, verdict="PASS", reviewers=2,
              round_no=0):
        return governor.store().record_plan_round(
            self.conn, "round-%s-%d" % (plan_id, round_no), plan_id, round_no,
            digest, verdict, reviewers, at="2026-12-23T00:00:02")

    def codes(self, report):
        return [(one["target"], one["code"]) for one in report.dispatch["refused"]]

    def pages(self, digest):
        return [row for row in gov_kit.events(self.conn, "council_gate")
                if digest in (row["entity_id"] or "")]


class Missing(Generated):
    def test_a_generated_plan_with_no_round_is_not_dispatched(self):
        governor = self.governor(project=kit.project())
        digest, _plan = self.harness_plan(governor)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_missing")])
        self.assertEqual(len(self.pages(digest)), 1, "one page for the digest")
        second = self.tick(governor)
        self.assertEqual(self.codes(second), [("t-1", "council_missing")])
        self.assertEqual(len(self.pages(digest)), 1, "the same page is not repeated")

    def test_a_round_for_another_digest_leaves_it_unpublished(self):
        governor = self.governor(project=kit.project())
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, OTHER_DIGEST)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_other_digest")])

    def test_a_round_edited_after_it_was_recorded_is_refused(self):
        governor = self.governor(project=kit.project())
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest)
        self.conn.execute("UPDATE plan_rounds SET verdict='FAIL' WHERE "
                          "plan_id=?", (plan,))
        self.conn.commit()
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_edited")])

    def test_a_round_that_did_not_pass_keeps_it_unpublished(self):
        governor = self.governor(project=kit.project())
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest, verdict="NOT CONVERGED")
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_not_passed")])


class Passed(Generated):
    def test_a_pass_bound_to_the_digest_lets_the_lane_start(self):
        governor = self.governor(project=kit.project())
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(report.dispatch["started"][0]["plan"], digest)
        self.assertEqual(self.pages(digest), [])

    def test_an_owner_plan_needs_no_round(self):
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(
            {row["verdict"] for row in self.conn.execute(
                "SELECT verdict FROM plan_rounds")}, set())


if __name__ == "__main__":
    unittest.main()
