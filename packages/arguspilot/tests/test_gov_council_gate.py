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
    def harness_plan(self, governor, body=kit.PLAN, tier="T2"):
        """A harness-authored plan at the home, endorsed by the owner's own line.

        The plan was drafted by the planner lane, so the marker the planner
        leaves (`planner.marker`) names the tier it was drafted at — that is what
        the gate reads for its reviewer count (`planner.tier_of`, one source).
        """
        import plan_home
        store = governor.store()
        conn = self.conn
        digest = plan_home.digest_of(body)
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (TICKET,)).fetchone() is None:
            store.create_ticket(conn, TICKET, "the fixture ticket", at="")
        tracker = governor._raw_tracker
        tracker.plans[TICKET] = ifc.PlanView("comment:1", digest, "v1", body)
        rows = [one for one in (tracker.comments.get(TICKET) or [])
                if not (one.body or "").startswith("## Implementation Plan")]
        tracker.comments[TICKET] = rows + [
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
        if tier:
            import planner
            planner._write(planner.marker(governor.config, TICKET),
                           {"phase": "done", "rounds": 0, "tier": tier,
                            "digest": digest, "pid": None,
                            "created": None})
        return digest, "plan-%s" % digest[:8]

    def round(self, governor, plan_id, digest, *, verdict="PASS", reviewers=2,
              round_no=0):
        return governor.store().record_plan_round(
            self.conn, "round-%s-%d" % (plan_id, round_no), plan_id, round_no,
            digest, verdict, reviewers, at="2026-12-23T00:00:02")

    def codes(self, report):
        return [(one["target"], one["code"]) for one in report.dispatch["refused"]]

    def comments(self, governor):
        """The pages the governor posted on the ticket, as the tracker holds them."""
        tracker = governor._raw_tracker
        rows = list(getattr(tracker, "comments", {}).get(TICKET) or [])
        return [one for one in rows
                if "the council gate refused" in (one.body or "")]

    def conditions(self):
        import pages
        rows = self.conn.execute(
            "SELECT entity_id, payload FROM events WHERE entity_type=? ORDER BY seq",
            (pages.CONDITION_ENTITY,)).fetchall()
        return [(row["entity_id"], json.loads(row["payload"] or "{}"))
                for row in rows]


class Missing(Generated):
    def test_a_generated_plan_with_no_round_is_not_dispatched(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, _plan = self.harness_plan(governor)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_missing")])
        posted = self.comments(governor)
        self.assertEqual(len(posted), 1, "one tracker comment, delivered once")
        self.assertIn(digest[:12], posted[0].body, "the page names the digest")
        second = self.tick(governor)
        self.assertEqual(self.codes(second), [("t-1", "council_missing")])
        self.assertEqual(len(self.comments(governor)), 1,
                         "the same condition is not posted twice")
        # a second bad plan of the same ticket, another digest: a second page
        other = kit.PLAN + "\n3. Another step.\n"
        self.harness_plan(governor, body=other)
        third = self.tick(governor)

        self.assertEqual(self.codes(third), [("t-1", "council_missing")])
        self.assertEqual(len(self.comments(governor)), 2,
                         "the digest is in the key, so another plan is told")

    def test_a_round_for_another_digest_leaves_it_unpublished(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, OTHER_DIGEST)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_other_digest")])

    def test_a_round_edited_after_it_was_recorded_is_refused(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest)
        self.conn.execute("UPDATE plan_rounds SET verdict='FAIL' WHERE "
                          "plan_id=?", (plan,))
        self.conn.commit()
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_edited")])

    def edited(self, field, sql, args):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest)
        self.conn.execute(sql, args(plan))
        self.conn.commit()
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], field)
        self.assertEqual(self.codes(report), [("t-1", "council_edited")], field)
        detail = report.dispatch["refused"][0]["detail"]
        self.assertIn(field, detail, (field, detail))

    def test_a_row_whose_verdict_was_edited_is_refused(self):
        self.edited("verdict", "UPDATE plan_rounds SET verdict='FAIL' WHERE "
                    "plan_id=?", lambda plan: (plan,))

    def test_a_row_whose_reviewer_count_was_edited_is_refused(self):
        self.edited("reviewer_count", "UPDATE plan_rounds SET reviewer_count=0 "
                    "WHERE plan_id=?", lambda plan: (plan,))

    def test_a_row_whose_artifact_hash_was_edited_is_refused(self):
        self.edited("artifact_hash", "UPDATE plan_rounds SET artifact_hash=? "
                    "WHERE plan_id=?", lambda plan: (OTHER_DIGEST, plan))

    def test_a_row_whose_round_number_was_edited_is_refused(self):
        self.edited("round_no", "UPDATE plan_rounds SET round_no=7 WHERE "
                    "plan_id=?", lambda plan: (plan,))

    def test_the_event_written_with_the_round_cannot_be_edited(self):
        """The store refuses the edit; the gate also checks the chain (belt)."""
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest)
        row = self.conn.execute(
            "SELECT id, payload FROM events WHERE entity_type='plan_round'"
        ).fetchone()
        body = json.loads(row["payload"])
        body["reviewer_count"] = 9
        with self.assertRaises(Exception) as caught:
            self.conn.execute("UPDATE events SET payload=? WHERE id=?",
                              (json.dumps(body, sort_keys=True), row["id"]))
        self.assertIn("append_only", str(caught.exception))
        self.conn.rollback()
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)

    def test_a_round_that_did_not_pass_keeps_it_unpublished(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest, verdict="NOT CONVERGED")
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(self.codes(report), [("t-1", "council_not_passed")])


class Passed(Generated):
    def test_a_pass_bound_to_the_digest_lets_the_lane_start(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor)
        self.round(governor, plan, digest)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(report.dispatch["started"][0]["plan"], digest)
        self.assertEqual(self.comments(governor), [""][:0],
                         "a PASS pages nothing")

    def test_an_owner_plan_needs_no_round(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        kit.seed_owner_plan(self, governor)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(
            {row["verdict"] for row in self.conn.execute(
                "SELECT verdict FROM plan_rounds")}, set())


class HowMany(Generated):
    """The count is the council's own table for the ticket's tier, not a floor."""

    def test_a_tier_one_ticket_is_dispatched_on_its_one_reviewer(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor, tier="T1")
        self.round(governor, plan, digest, reviewers=1)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)

    def test_a_thin_round_at_a_higher_tier_is_refused_by_name(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor, tier="T2")
        self.round(governor, plan, digest, reviewers=1)
        report = self.tick(governor)
        self.assertEqual(self.codes(report), [("t-1", "council_too_few")],
                         report.dispatch)
        self.assertIn("T2 needs 2", report.dispatch["refused"][0]["detail"])

    def test_an_unknown_tier_needs_the_highest_count(self):
        # the fixture records its own plan below: the kit seeds none here, or the
        # same text (the kit's plan) would be recorded twice
        governor = self.governor(project=kit.project(), page_ticket=TICKET,
                                 plans=False)
        digest, plan = self.harness_plan(governor, tier=None)   # no marker
        self.round(governor, plan, digest, reviewers=2)
        report = self.tick(governor)
        self.assertEqual(self.codes(report), [("t-1", "council_too_few")],
                         report.dispatch)
        self.assertIn("unknown tier needs 3",
                      report.dispatch["refused"][0]["detail"])
        # and the highest count passes it
        self.conn.execute("DELETE FROM plan_rounds")
        self.conn.commit()
        self.round(governor, plan, digest, reviewers=3, round_no=1)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)


if __name__ == "__main__":
    unittest.main()
