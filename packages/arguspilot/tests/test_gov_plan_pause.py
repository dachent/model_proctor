#!/usr/bin/env python3
"""PLN-5: the tick watches the plan the run started on, and the owner ends the pause.

`core/plan_watch.py` holds the rules; until train 8 nothing in the product called
`watch`/`resume`, so a material plan edit changed nothing a run could see. The
tests here drive the shipped governor's own tick over the kit's fake adapter
family:

  * a material edit to the ticket's plan pauses the run in the tick, pages the
    owner once with the line the resume takes, and dispatch starts and wakes
    nothing there;
  * an edit that leaves the digest alone (another locator or version) is not
    material and pauses nothing;
  * the owner's own `PLAN <KEY> <digest>` comment, read from the ticket's thread,
    ends the pause in the next tick and the lane is dispatched to again;
  * an account the platform says the governor also writes as (`shared`) takes
    nothing: the pause stays.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_plan_pause.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import plan_home  # noqa: E402
from gov_kit import GovCase  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
JIRA_OWNER = "000000000000000000000001"      # an invented account id, not a name
GOVERNOR = "000000000000000000000009"

EDITED = (gov_kit.KIT_PLAN_TEXT
          + "3. One more step the owner added while the lane codes.\n")


class Base(GovCase):
    """One governor, kept across ticks; its tracker holds the owner's words."""

    def project(self, owner=JIRA_OWNER):
        body = dict(gov_kit.PROJECT)
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ")
        if owner:
            body["tracker"]["owner"] = owner
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def governor_with_owner(self, owner=JIRA_OWNER, mine=GOVERNOR):
        governor = self.governor(project=self.project(owner))
        # the platform states the author of the comments the governor posts
        governor._raw_tracker.author = mine
        return governor

    # -- the ledger's own rows ---------------------------------------------
    def run_row(self, governor):
        conn = governor.store().connection()
        row = conn.execute("SELECT id, ticket_key, state, session_id FROM runs "
                           "ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "no run was opened")
        return dict(row)

    def run_events(self, governor, run_id):
        conn = governor.store().connection()
        out = []
        for row in conn.execute(
                "SELECT payload FROM events WHERE entity_type='plan_watch' AND "
                "entity_id=? ORDER BY seq", (run_id,)).fetchall():
            out.append(row[0])
        return out

    # -- the platform's own acts -------------------------------------------
    def edit_plan(self, governor, text=EDITED, locator="comment:2",
                  version="v2"):
        governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            locator, plan_home.digest_of(text), version, text)

    def relabel_plan(self, governor, locator="comment:9", version="v9"):
        current = governor._raw_tracker.plans[TICKET]
        governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            locator, current.digest, version, current.body)

    def answer(self, governor, body, author=JIRA_OWNER, comment_id="3001"):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(comment_id, author, "2026-12-26T00:00:00", body=body,
                        key=TICKET))

    def comments(self, governor):
        return [one.body for one in
                governor._raw_tracker.read_comments(TICKET)]

    def paused_codes(self, report):
        return [one.get("code") for one in report.dispatch.get("no_start") or ()]


class Pause(Base):
    def test_a_material_edit_pauses_the_run_and_pages_the_line(self):
        governor = self.governor_with_owner()
        self.tick(governor)
        run = self.run_row(governor)
        self.assertEqual(run["state"], "ACTIVE", run)
        self.edit_plan(governor)
        report = self.tick(governor)
        run = self.run_row(governor)
        self.assertEqual(run["state"], "PAUSED", run)
        self.assertEqual([one["run"] for one in
                          report.plan_pause["paused"]], [run["id"]],
                         report.plan_pause)
        self.assertIn("plan_paused", self.paused_codes(report), report.dispatch)
        self.assertEqual(report.dispatch.get("started"), [], report.dispatch)
        self.assertEqual(report.dispatch.get("woken"), [], report.dispatch)
        # one page, carrying the line the resume takes
        line = plan_home.owner_line(TICKET, plan_home.digest_of(EDITED))
        bodies = self.comments(governor)
        paged = [body for body in bodies if line in body]
        self.assertEqual(len(paged), 1, bodies)
        # the same edit on the next tick is already recorded: no second page
        again = self.tick(governor)
        self.assertEqual(again.plan_pause["paused"], [], again.plan_pause)
        bodies = self.comments(governor)
        self.assertEqual(len([body for body in bodies if line in body]), 1,
                         bodies)

    def test_a_relabelled_plan_is_not_material(self):
        governor = self.governor_with_owner()
        self.tick(governor)
        self.relabel_plan(governor)
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "ACTIVE")
        self.assertEqual(report.plan_pause["paused"], [], report.plan_pause)
        self.assertNotIn("plan_paused", self.paused_codes(report),
                         report.dispatch)


class Resume(Base):
    def paused(self, governor, author=GOVERNOR):
        # the platform states the author of every comment the governor writes;
        # `owner_channel.own_account` reads the governor's account from them
        self.tick(governor)                     # starts the lane
        # a login shared from the start opens no run at all (O47 r31, the node
        # below); here it becomes shared under a run that is already open
        governor._raw_tracker.author = author
        self.edit_plan(governor)
        self.tick(governor)                     # pauses it, pages the line
        self.assertEqual(self.run_row(governor)["state"], "PAUSED")
        self.hold(governor)
        self.tick(governor)
        import owner_channel
        self.assertEqual(owner_channel.channel_state(governor, "tracker"),
                         "ok" if author != JIRA_OWNER else "owner_account_shared")
        return plan_home.digest_of(EDITED)

    def hold(self, governor):
        """The owner's own hold on the ticket, through the register's writer."""
        import grant_register
        register = grant_register.AuthorityRegister(governor.store())
        return register.place_hold(
            "ticket:" + TICKET, "the owner is looking at the plan change",
            "jira:comment:910", [ifc.HoldPredicate("at_green", at_id="AT-1")])

    def test_the_owners_line_ends_the_pause_and_the_lane_runs_again(self):
        governor = self.governor_with_owner()
        digest = self.paused(governor)
        self.answer(governor, plan_home.owner_line(TICKET, digest))
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "ACTIVE")
        self.assertEqual(len(report.plan_pause["resumed"]), 1,
                         report.plan_pause)
        self.assertEqual(report.plan_pause["resumed"][0]["status"], "resumed")
        self.assertNotIn("plan_paused", self.paused_codes(report),
                         report.dispatch)
        # the register holds the owner's line, once, at the platform's source
        conn = governor.store().connection()
        rows = conn.execute("SELECT id, kind, author_kind, source_id, text FROM "
                            "rulings WHERE id LIKE 'plan-line-%'").fetchall()
        self.assertEqual(len(rows), 1, [dict(one) for one in rows])
        self.assertEqual(rows[0]["author_kind"], "owner")
        self.assertTrue(rows[0]["source_id"].startswith("jira:comment:"),
                        dict(rows[0]))

    def test_a_shared_account_takes_nothing(self):
        governor = self.governor_with_owner()
        # the platform states the governor's own page as written by the owner
        digest = self.paused(governor, author=JIRA_OWNER)
        self.answer(governor, plan_home.owner_line(TICKET, digest),
                    author=JIRA_OWNER)
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "PAUSED")
        self.assertEqual(report.plan_pause["resumed"], [], report.plan_pause)
        self.assertIn("plan_paused", self.paused_codes(report), report.dispatch)

    def test_a_login_shared_from_the_start_opens_no_run(self):
        """O47 r31: one login for the owner and the harness is refused first."""
        governor = self.governor_with_owner(mine=JIRA_OWNER)
        report = self.tick(governor)
        conn = governor.store().connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                         0, report.dispatch)
        self.assertIn("is this harness's own", str(report.dispatch))


class PageRetried(Base):
    """PLN-5: the page is written on every tick the pause is open, not once."""

    def test_a_pause_whose_page_was_refused_is_paged_on_a_later_tick(self):
        governor = self.governor_with_owner()
        self.tick(governor)                     # starts the lane
        self.edit_plan(governor)
        line = plan_home.owner_line(TICKET, plan_home.digest_of(EDITED))
        # the governor cannot write for one tick: no page policy, so no writer,
        # and the page is refused before anything is sent
        policy = governor.policy
        governor.policy = {}
        governor._writer = None
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "PAUSED")
        self.assertEqual([one["run"] for one in report.plan_pause["paused"]],
                         [self.run_row(governor)["id"]], report.plan_pause)
        self.assertTrue(report.plan_pause["named"], report.plan_pause)
        self.assertFalse([body for body in self.comments(governor)
                          if line in body], self.comments(governor))
        governor.policy = policy
        governor._writer = None
        report = self.tick(governor)            # nothing moved; the page is owed
        self.assertEqual(self.run_row(governor)["state"], "PAUSED")
        bodies = [body for body in self.comments(governor) if line in body]
        self.assertEqual(len(bodies), 1, self.comments(governor))
        # and the next tick is the same page, not a second one
        self.tick(governor)
        bodies = [body for body in self.comments(governor) if line in body]
        self.assertEqual(len(bodies), 1, self.comments(governor))


class Removed(Base):
    """READ8-A 1: a removed plan is a page that says so, then the real line."""

    def remove_plan(self, governor):
        governor._raw_tracker.plans.pop(TICKET, None)

    def test_a_removed_plan_pages_no_line_and_the_published_one_does(self):
        governor = self.governor_with_owner()
        self.tick(governor)                     # starts the lane on the kit plan
        self.remove_plan(governor)
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "PAUSED")
        self.assertEqual(report.plan_pause["paused"][0]["reasons"],
                         ["plan_removed"], report.plan_pause)
        bodies = self.comments(governor)
        removed = [body for body in bodies if "has been removed" in body]
        self.assertEqual(len(removed), 1, bodies)
        # no line that cannot work: the removed pause has no digest to name
        self.assertNotIn("PLAN %s" % TICKET, removed[0], removed[0])
        self.assertIn("Publish a plan", removed[0], removed[0])
        # the plan is published: the tick pages the line that ends the pause
        text = EDITED
        digest = plan_home.digest_of(text)
        governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            "comment:2", digest, "v2", text)
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "PAUSED")
        line = plan_home.owner_line(TICKET, digest)
        bodies = self.comments(governor)
        self.assertEqual(len([body for body in bodies if line in body]), 1,
                         bodies)
        self.assertEqual(len([body for body in bodies if "has been removed" in body]),
                         1, "the removed page was posted again")


class HarnessPlan(Base):
    """PLN-5: the reference is the digest, so the harness's own move pauses too."""

    def test_a_plan_the_harness_published_during_the_run_pauses(self):
        governor = self.governor_with_owner()
        self.tick(governor)                     # starts the lane on the kit plan
        digest = plan_home.digest_of(EDITED)
        governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            "comment:2", digest, "v2", EDITED)
        # the harness's own writer, the call plan_publish makes when a plan is
        # published: the home's current digest moves with the platform's text
        store = governor.store()
        plan_home.record_current(
            store, store.connection(), TICKET, digest=digest, locator="comment:2",
            version="v2", author_source="the harness's planner",
            cause="planner_published")
        report = self.tick(governor)
        self.assertEqual(self.run_row(governor)["state"], "PAUSED")
        self.assertEqual(report.plan_pause["paused"][0]["reasons"],
                         ["digest_moved"], report.plan_pause)
        self.assertIn("plan_paused", self.paused_codes(report), report.dispatch)


if __name__ == "__main__":
    unittest.main()
