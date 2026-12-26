#!/usr/bin/env python3
"""The owner's comment is the one act a gated action waits for (AUT-2, AUT-1 R8).

The gate here is a hold the owner placed: the tick evaluates its predicates and
leaves it held, and the action it gates waits. Then the owner writes one line on
the ticket — after the line that placed the hold — and the same tick's owner
channel releases exactly that hold. The rules the lead's reading put in writing
are each a case here:

  * old words: a GO written before the hold counts for nothing;
  * who: the tracker's author is `tracker.owner`, so a Jira-shaped account id
    matches and the code host's name does not;
  * a transient failure does not spend the word — the next tick applies it once;
  * a comment is marked read only when its act was taken or refused for good;
  * nothing is written when nothing happened;
  * the owner is told, once, in one short comment.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_ops_b_owner_channel.py" -v
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import grant_register  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
OTHER = "PROJ-2"
JIRA_OWNER = "5b10ac8d82e05b22cc7d4ef5"      # an account id, not a name
STRANGER = "5b10ac8d82e05b22cc7d4ef6"
PLACED = 900


class OwnerChannel(GovCase):
    """One governor, kept across ticks; its tracker holds the owner's answers."""

    def _project(self, owner=JIRA_OWNER):
        body = dict(gov_kit.PROJECT)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ")
        if owner:
            body["tracker"]["owner"] = owner
        return body

    def _governor(self, owner=JIRA_OWNER, mine="svc-agent"):
        """The governor; the platform states its account on the comments it wrote.

        The channel learns the governor's account from the `author_id` the
        platform gives its own page — nothing declared counts. The double states
        `mine` there, which is not the owner's.
        """
        governor = self.governor(project=self._project(owner))
        governor._mine = mine
        return governor

    def _state_account(self, governor, account=None):
        """What the platform states as the author of the comments it wrote."""
        account = account or getattr(governor, "_mine", "svc-agent")
        comments = governor._raw_tracker.comments.get(TICKET) or []
        rewritten = []
        for one in comments:
            body = getattr(one, "body", "") or ""
            if "bvh:" in body:                 # the governor's own comment
                one = ifc.Comment(one.comment_id, account, one.at, body=body,
                                  key=getattr(one, "key", None))
            rewritten.append(one)
        if rewritten:
            governor._raw_tracker.comments[TICKET] = rewritten

    def _register(self):
        import ledger as ledger_module
        return grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))

    def _hold(self, ticket=TICKET):
        hold = self._register().place_hold(
            "ticket:" + ticket, "the owner said to wait before this lands",
            "jira:comment:%d" % PLACED,
            [ifc.HoldPredicate("at_green", at_id="AT-999")])
        self.hold_id = hold.hold_id
        return hold

    def _state(self, hold_id=None):
        wanted = hold_id or self.hold_id
        for one in self._register().holds() or ():
            if one.hold_id == wanted:
                return one
        return None

    def _answer(self, governor, body, author=JIRA_OWNER, comment_id=None):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(str(comment_id or self._next()), author,
                        "2026-12-26T00:00:00", body=body, key=TICKET))

    def _next(self):
        self._ids = getattr(self, "_ids", 1000) + 1
        return self._ids

    def _events(self, governor):
        conn = governor.store().connection()
        out = []
        for row in conn.execute("SELECT payload FROM events WHERE "
                                "entity_type='owner_channel'"):
            try:
                out.append(json.loads(row["payload"] or "{}"))
            except ValueError:
                continue
        return out

    def _acts(self, governor):
        return [one for body in self._events(governor)
                for one in body.get("acts") or ()]

    def _paged(self, governor, at=0):
        """A tick that writes the item's own page; the page's id is the floor."""
        return self.tick(governor)

    # -- 1. old words ---------------------------------------------------
    def test_1_a_go_written_before_the_hold_releases_nothing(self):
        governor = self._governor()
        self._answer(governor, "GO " + TICKET, comment_id=1000)
        self._hold()
        self._paged(governor)
        self._state_account(governor)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")

    def test_2_a_go_after_the_placing_line_releases_it(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
        self._state_account(governor)
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)
        released = self._state()
        self.assertEqual(released.state, "released", released)
        acts = self._acts(governor)
        self.assertEqual([one["done"] for one in acts], ["hold_released"], acts)
        self.assertTrue(acts[0]["source"].startswith("jira:comment:"), acts)

    def test_3_an_answer_before_the_page_answers_nothing(self):
        governor = self._governor()
        self._hold()
        self._answer(governor, "GO " + TICKET)
        self._paged(governor)                 # the page lands after the line
        self.tick(governor)
        self.assertEqual(self._state().state, "held")

    # -- 2. who ---------------------------------------------------------
    def test_4_the_code_hosts_name_is_not_the_trackers_owner(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
        self._answer(governor, "GO " + TICKET, author="acct-code-owner")
        self.tick(governor)
        self.assertEqual(self._state().state, "held")

    def test_5_a_strangers_go_is_relayed_and_releases_nothing(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
        self._answer(governor, "GO " + TICKET, author=STRANGER)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        self.assertTrue([b for b in self._events(governor) if b.get("relayed")])

    def test_6_no_tracker_owner_is_not_configured(self):
        governor = self._governor(owner="")
        self._hold()
        self._paged(governor)
        self._state_account(governor)
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        conn = governor.store().connection()
        body = json.loads(conn.execute(
            "SELECT payload FROM events WHERE entity_type='owner_account' "
            "ORDER BY seq DESC LIMIT 1").fetchone()[0])
        self.assertEqual(body["state"], "not_configured")

    # -- 3. lost act ----------------------------------------------------
    def test_7_a_transient_failure_keeps_the_word_for_the_next_tick(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
        self._state_account(governor)
        self._answer(governor, "GO " + TICKET)
        real = grant_register.AuthorityRegister.release_hold
        calls = {"n": 0}
        faults = ("lock_held", "adapter_unknown")

        def once(self_, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] <= len(faults):
                # a busy ledger, then a tracker that is down: neither is the
                # act's own refusal, so the word stays unread
                raise ifc.InterfaceRefused("OwnerChannel", "release_hold",
                                           faults[calls["n"] - 1], "down")
            return real(self_, *args, **kwargs)

        grant_register.AuthorityRegister.release_hold = once
        try:
            self.tick(governor)
            self.assertEqual(self._state().state, "held")
            self.tick(governor)
            self.assertEqual(self._state().state, "held")
            self.tick(governor)
        finally:
            grant_register.AuthorityRegister.release_hold = real
        self.assertEqual(self._state().state, "released")
        self.assertEqual(calls["n"], 3)

    # -- 6. growth ------------------------------------------------------
    def test_8_nothing_is_written_when_nothing_was_read(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
        before = len(self._events(governor))
        self.tick(governor)
        self.tick(governor)
        self.assertEqual(len(self._events(governor)), before)

    # -- 7. the owner sees it ------------------------------------------
    def test_9_the_owner_is_told_once_in_one_comment(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
        self._state_account(governor)
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)
        comments = [one for one in governor._raw_tracker.comments[TICKET]
                    if "bvh:ownerchan:" in (getattr(one, "body", "") or "")]
        self.assertEqual(len(comments), 1, comments)
        self.assertIn("hold_released", comments[0].body)
        self.tick(governor)
        again = [one for one in governor._raw_tracker.comments[TICKET]
                 if "bvh:ownerchan:" in (getattr(one, "body", "") or "")]
        self.assertEqual(len(again), 1, again)

    def test_10_an_unclear_comment_is_told_the_lines_that_would_work(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
        self._answer(governor, "let this wait until the suites are green")
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        told = [one for one in governor._raw_tracker.comments[TICKET]
                if "bvh:ownerchan:" in (getattr(one, "body", "") or "")]
        self.assertEqual(len(told), 1, told)
        self.assertIn("GO " + TICKET, told[0].body)


    def test_11_a_shared_account_takes_nothing_and_writes_one_answer(self):
        """The governor writes as the owner: one page, no grant, ever."""
        governor = self._governor(mine=JIRA_OWNER)
        self._hold()
        self.tick(governor)
        self._state_account(governor, JIRA_OWNER)
        for _ in range(2):
            self.tick(governor)
        conn = governor.store().connection()
        body = json.loads(conn.execute(
            "SELECT payload FROM events WHERE entity_type='owner_account' "
            "ORDER BY seq DESC LIMIT 1").fetchone()[0])
        self.assertEqual(body["state"], "owner_account_shared", body)
        self.assertEqual(self._state().state, "held")
        written = [one for one in governor._raw_tracker.comments.get(TICKET, [])
                   if "bvh:" in (getattr(one, "body", "") or "")]
        self.assertEqual(len(written), 1, [one.comment_id for one in written])

    def test_12_an_unknown_account_takes_nothing(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)          # the page: the account is still unknown
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        conn = governor.store().connection()
        body = json.loads(conn.execute(
            "SELECT payload FROM events WHERE entity_type='owner_account' "
            "ORDER BY seq DESC LIMIT 1").fetchone()[0])
        self.assertEqual(body["state"], "owner_account_unknown", body)

    def test_13_the_governors_own_answer_is_never_read(self):
        """Its page and its reply carry its marker and its own remote id."""
        governor = self._governor()
        self._hold()
        self.tick(governor)                    # the page
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)                    # the act and the reply
        before = len([one for one in governor._raw_tracker.comments[TICKET]
                      if "bvh:" in (getattr(one, "body", "") or "")])
        for _ in range(2):
            self.tick(governor)
        after = len([one for one in governor._raw_tracker.comments[TICKET]
                     if "bvh:" in (getattr(one, "body", "") or "")])
        self.assertEqual(after, before)
        self.assertEqual(self._state().state, "released")


    LANE = "s7a/lane-a"
    SHA = "a" * 40
    BRANCH = "step/s7a/lane-a"

    class Host:
        """The platform double the closure reads: a branch, one PR, at one sha."""

        def __init__(self, sha, branch):
            self.sha, self.branch = sha, branch

        def read_head(self, branch):
            if branch != self.branch:
                raise ifc.InterfaceRefused("CodeHost", "read_head",
                                           ifc.ADAPTER_UNKNOWN, branch)
            return self.sha

        def _view(self, number, base_ref):
            return ifc.PrView(number=number, repo="example/repo",
                              head_ref=self.branch, head_sha=self.sha,
                              base_ref=base_ref, base_sha="b" * 40,
                              author_id="acct-agent", state="OPEN")

        def list_prs(self, base_ref):
            return [self._view(7, base_ref)]

        def pr_state(self, number):
            return self._view(number, "integration/s1")

    def _ask(self, governor, subject=TICKET, acceptance="acceptance one"):
        """One Done ask through `dispatch.ask_done`, the product's own recorder."""
        import dispatch
        return dispatch.ask_done(
            governor.store(), self.conn, subject,
            code_host=self.Host(self.SHA, self.BRANCH),
            leases=governor.leases(), repo="example/repo",
            base_ref="integration/s1", lane=self.LANE, branch=self.BRANCH,
            verified_sha=self.SHA, acceptance=acceptance)

    def test_14_ask_page_line_grant_that_the_closure_finds(self):
        governor = self._governor()
        asked = self._ask(governor)
        self.tick(governor)                       # the page goes out
        pages = [one for one in governor._raw_tracker.comments.get(TICKET, [])
                 if "bvh:page:ask:" in (getattr(one, "body", "") or "")]
        self.assertEqual(len(pages), 1, [one.comment_id for one in
                                         governor._raw_tracker.comments.get(TICKET, [])])
        # the facts are dispatch's own row, not a test's event
        self.assertIn("pr %s" % asked["pr"], pages[0].body)
        self.assertIn(asked["landed"], pages[0].body)
        # exactly the line the register and the closure take, and how to say no
        import done_ask
        line = done_ask.done_line(TICKET, asked["acceptance_hash"])
        self.assertIn(line, pages[0].body)
        self.assertIn("write nothing", pages[0].body)
        # the owner answers with that line, after the page
        self._answer(governor, line)
        self.tick(governor)
        acts = self._acts(governor)
        self.assertEqual([one["done"] for one in acts], ["grant"], acts)
        # the closure's own two calls find it, at its own scope and action
        register = self._register()
        scope = done_ask.grant_scope(TICKET, asked["acceptance_hash"])
        live = register.require_grant(scope)
        self.assertEqual(live.scope, scope)
        self.assertTrue(live.expires_at, live)
        self.assertTrue(live.source_id.startswith("jira:comment:"), live)
        # the closure's own consume, with its own action id, takes it exactly once
        action = "done:%s:%s" % (TICKET, asked["acceptance_hash"][:12])
        spent = register.consume_grant(live.grant_id, action_id=action,
                                       event_id="grant:%s:1" % live.grant_id)
        self.assertEqual(spent.consumed_at is not None, True)

    def test_15_a_second_ask_on_one_ticket_is_shown_again(self):
        governor = self._governor()
        self._ask(governor, acceptance="acceptance one")
        self.tick(governor)
        pages = [one for one in governor._raw_tracker.comments.get(TICKET, [])
                 if "bvh:page:ask:" in (getattr(one, "body", "") or "")]
        self._answer(governor, "DONE %s %s" % (TICKET, "0" * 64))
        self.tick(governor)
        # a second ask, another acceptance, on the same ticket
        self._ask(governor, acceptance="acceptance two")
        self.tick(governor)
        pages = [one for one in governor._raw_tracker.comments.get(TICKET, [])
                 if "bvh:page:ask:" in (getattr(one, "body", "") or "")]
        self.assertEqual(len(pages), 2, [one.comment_id for one in pages])


class PortAccount(unittest.TestCase):
    """The Jira port states its account; a declared one may only confirm it."""

    def _port(self, answer):
        import jira_adapter
        port = jira_adapter.JiraTrackerAdapter()
        port._principal_cache = None
        port._myself = lambda: answer
        return port

    def test_the_platforms_own_answer_is_the_account(self):
        port = self._port({"accountId": "5b10ac8d82e05b22cc7d4ef5"})
        self.assertEqual(port.principal, "5b10ac8d82e05b22cc7d4ef5")
        # cached: a second call asks nothing
        port._myself = lambda: {}
        self.assertEqual(port.principal, "5b10ac8d82e05b22cc7d4ef5")

    def test_a_refused_or_empty_answer_is_unknown(self):
        def refused():
            raise RuntimeError("the platform is down")
        port = self._port(None)
        port._myself = refused
        self.assertEqual(port.principal, "")
        self.assertEqual(self._port({}).principal, "")

    def test_a_declared_account_that_differs_is_refused(self):
        port = self._port({"accountId": "5b10ac8d82e05b22cc7d4ef5"})
        port.declared_principal = "000000000000000000000000"
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            port.principal_account()
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertEqual(port.principal, "")

    def test_a_declared_account_that_agrees_is_kept(self):
        port = self._port({"accountId": "5b10ac8d82e05b22cc7d4ef5"})
        port.declared_principal = "5b10ac8d82e05b22cc7d4ef5"
        self.assertEqual(port.principal_account(), "5b10ac8d82e05b22cc7d4ef5")


if __name__ == "__main__":
    unittest.main()
