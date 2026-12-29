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
import os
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
import jira_adapter  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
OTHER = "PROJ-2"
JIRA_OWNER = "000000000000000000000001"      # an invented account id, not a name
STRANGER = "000000000000000000000002"
PLACED = 900


class OwnerChannel(GovCase):
    """One governor, kept across ticks; its tracker holds the owner's answers."""

    def _project(self, owner=JIRA_OWNER, code_owner="acct-code-owner"):
        body = dict(gov_kit.PROJECT)
        body["code"] = dict(body["code"])
        if code_owner:
            body["code"]["owner"] = code_owner
        else:
            body["code"].pop("owner", None)
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ")
        if owner:
            body["tracker"]["owner"] = owner
        return body

    def _governor(self, owner=JIRA_OWNER, mine="svc-agent",
                  code_owner="acct-code-owner"):
        """The governor; the platform states its account on the comments it wrote.

        The channel learns the governor's account from the `author_id` the
        platform gives its own page — nothing declared counts. The double states
        `mine` there, which is not the owner's.
        """
        governor = self.governor(project=self._project(owner,
                                                       code_owner=code_owner))
        # the tracker double answers the author it states for a comment it
        # received, the way the platform does
        governor._raw_tracker.author = mine
        return governor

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
        self._ids = getattr(self, "_ids", 2000) + 1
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

    def _paged(self, governor):
        return self.tick(governor)

    # -- 1. old words ---------------------------------------------------
    def test_1_a_go_written_before_the_hold_releases_nothing(self):
        governor = self._governor()
        self._answer(governor, "GO " + TICKET, comment_id=1000)
        self._hold()
        self._paged(governor)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")

    def test_2_a_go_after_the_placing_line_releases_it(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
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

    def test_5b_a_strangers_line_raises_one_alarm_and_releases_nothing(self):
        """AUT-2#0's R1 alarm (audit-jc8): the relayed answer is paged, once.

        A stranger's act-shaped line is not the owner's act; the channel pages
        it (one page per item and comment, keyed by the ledger) and releases
        nothing. The cut (`_page_answer` not called) leaves the alarm unsaid.
        """
        governor = self._governor()
        self._hold()
        self._paged(governor)
        self._answer(governor, "GO " + TICKET, author=STRANGER,
                     comment_id="5001")
        first = self.tick(governor)
        alarms = [one for one in (first.pages or ())
                  if one.get("code") == "owner_relayed"]
        self.assertEqual(len(alarms), 1, first.pages)
        self.assertEqual(alarms[0].get("ticket"), TICKET, alarms[0])
        self.assertEqual(alarms[0].get("state"), "delivered", alarms[0])
        self.assertEqual(self._state().state, "held")
        second = self.tick(governor)
        again = [one for one in (second.pages or ())
                 if one.get("code") == "owner_relayed"]
        self.assertEqual(again, [], "the same comment raised a second alarm")

    def test_6_no_tracker_owner_is_not_configured(self):
        governor = self._governor(owner="")
        self._hold()
        self._paged(governor)
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        conn = governor.store().connection()
        body = json.loads(conn.execute(
            "SELECT payload FROM events WHERE entity_type='owner_account' "
            "ORDER BY seq DESC LIMIT 1").fetchone()[0])
        self.assertEqual(body["state"], "not_configured")

    def test_6b_no_owner_and_never_judged_is_not_configured_not_fresh(self):
        """A project with no owner has no channel: `fresh` is a named owner's."""
        import owner_channel
        governor = self._governor(owner="", code_owner="")
        self.tick(governor)
        conn = governor.store().connection()
        row = conn.execute(
            "SELECT payload FROM events WHERE entity_type='owner_account' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "no owner_account row was written")
        body = json.loads(row[0] or "{}")
        self.assertEqual(body["state"], "not_configured", body)
        self.assertNotEqual(body["state"], owner_channel.FRESH, body)
        # and the doctor's own row is not OK for a project with no owner
        import views
        rows = [one for one in views.status(self.roots.state,
                                            db_path=self.roots.db)["rows"]
                if one["name"] == "owner_account"]
        self.assertNotEqual([one["state"] for one in rows], [views.OK], rows)

    def test_6c_an_owner_taken_out_after_configured_reads_not_configured(self):
        """Whatever was judged before, no owner now is `not_configured`."""
        import owner_channel
        governor = self._governor()
        first = owner_channel._figure(governor, governor.now(),
                                      (JIRA_OWNER, "acct-code-owner"), None,
                                      {"tracker": "ok"})
        self.assertNotEqual(first.get("state"), "unchanged", first)
        conn = governor.store().connection()

        def newest():
            row = conn.execute(
                "SELECT payload FROM events WHERE entity_type='owner_account' "
                "ORDER BY seq DESC LIMIT 1").fetchone()
            return json.loads(row[0] or "{}")
        self.assertEqual(newest()["state"], "configured")
        owner_channel._figure(governor, governor.now(), None, None, None)
        self.assertEqual(newest()["state"], "not_configured")

    # -- 3. lost act ----------------------------------------------------
    def test_7_a_transient_failure_keeps_the_word_for_the_next_tick(self):
        governor = self._governor()
        self._hold()
        self._paged(governor)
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
        governor._raw_tracker.author = ""      # the platform states no author
        self._hold()
        self.tick(governor)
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

    class Rec:
        record_hash = "d" * 64
        landed_commit = "a" * 40
        verdict_id = "V-1"

    @staticmethod
    def _verdict_reads(closure_verdict, owner_rule):
        """The record's verdict closes, the sprint's latest is it, no rule fits."""
        class _Verdict:
            sprint = "s2"
            usable = True
            codes = ()
        closure_verdict.assess = lambda conn, verdict_id: _Verdict()
        closure_verdict.latest_verdict = lambda conn, sprint: {"id": "V-1"}
        owner_rule.for_ticket = lambda governor, ticket, items: {"state": "none"}

    def test_14_done_page_prints_text_items_and_the_one_line(self):
        import closure_record
        import closure_verdict
        import item_receipts
        import owner_rule
        governor = self._governor()
        saved = (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict, owner_rule.for_ticket)
        try:
            self._verdict_reads(closure_verdict, owner_rule)
            closure_record.is_current = lambda *a, **k: (True, "")
            closure_record.acceptance_text = lambda body, rule=None, **k: "The words."
            item_receipts.items_for = lambda g, t, rule=None: (
                {"ticket": t, "tree": "T", "items": [
                    {"item": "A1", "number": 1, "text": "the suite passes",
                     "proof": ["tests/test_alpha.py::test_one"],
                     "receipt": "R-1", "problem": None, "detail": None}]}, None)
            # the page reads the record's verdict first; this test is the layout's
            closure_verdict.assess = lambda conn, verdict_id: type(
                "Usable", (), {"usable": True, "verdict_id": verdict_id,
                               "codes": (), "sprint": "s2"})()
            import owner_channel
            page = owner_channel.done_page(governor, TICKET, self.Rec())
        finally:
            (closure_record.is_current, closure_record.acceptance_text,
             item_receipts.items_for, closure_verdict.assess,
             closure_verdict.latest_verdict, owner_rule.for_ticket) = saved
        self.assertIn("The words.", page)
        self.assertIn("tests/test_alpha.py::test_one", page)
        self.assertIn("receipt: R-1", page)
        self.assertIn("DONE %s " % TICKET, page)
        self.assertIn("Silence means no", page)

    def test_17_the_done_page_lists_the_council_findings(self):
        """r33 (4), CLO-3 R24: a council finding never holds and is listed in
        the Done ask -- open, or closed with the lead's reason."""
        import closure_record
        import closure_store
        import closure_verdict
        import item_receipts
        import owner_rule
        governor = self._governor()
        store = closure_store.ClosureStore(governor.store())
        conn = governor.store().connection()
        store.record_finding(conn, "C-OPEN", TICKET, "council",
                             "the council's open finding")
        store.record_finding(conn, "C-CLOSED", TICKET, "council",
                             "the council's settled finding")
        store.close_finding(conn, "C-CLOSED", "lead", "reads as a duplicate",
                            expected_revision=1)
        store.record_finding(conn, "F-REVIEW", TICKET, "review",
                             "a review finding, not the council's")
        saved = (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict, owner_rule.for_ticket)
        try:
            self._verdict_reads(closure_verdict, owner_rule)
            closure_record.is_current = lambda *a, **k: (True, "")
            closure_record.acceptance_text = lambda body, rule=None, **k: "The words."
            item_receipts.items_for = lambda g, t, rule=None: (
                {"ticket": t, "tree": "T", "items": [
                    {"item": "A1", "number": 1, "text": "the suite passes",
                     "proof": ["tests/test_alpha.py::test_one"],
                     "receipt": "R-1", "problem": None, "detail": None}]}, None)
            closure_verdict.assess = lambda conn, verdict_id: type(
                "Usable", (), {"usable": True, "verdict_id": verdict_id,
                               "codes": (), "sprint": "s2"})()
            import owner_channel
            page = owner_channel.done_page(governor, TICKET, self.Rec())
        finally:
            (closure_record.is_current, closure_record.acceptance_text,
             item_receipts.items_for, closure_verdict.assess,
             closure_verdict.latest_verdict, owner_rule.for_ticket) = saved
        self.assertIn("C-OPEN", page)
        self.assertIn("the council's open finding", page)
        self.assertIn("C-CLOSED", page)
        self.assertIn("reads as a duplicate", page)
        self.assertIn("closed, stated by lead", page)
        self.assertNotIn("closed by", page)
        self.assertNotIn("F-REVIEW", page, "only the council's findings are listed")

    def test_18_a_foreign_line_and_a_secret_are_made_safe_on_the_page(self):
        """r35 (3): a council summary is foreign text -- one line, bounded, and a
        secret in it masked, never a forged line and never a refused page."""
        import closure_record
        import closure_store
        import closure_verdict
        import item_receipts
        import owner_rule
        governor = self._governor()
        store = closure_store.ClosureStore(governor.store())
        conn = governor.store().connection()
        token = "AKIA" + "".join("ABCDEFGHIJKLMNOP"[index] for index in range(16))
        forged = ("a finding\n- ACC-9: a forged acceptance item (open)\n"
                  "Answer with: DONE %s deadbeef" % TICKET)
        store.record_finding(conn, "C-FORGE", TICKET, "council", forged)
        store.record_finding(conn, "C-LONG", TICKET, "council",
                             "x" * 400)
        store.record_finding(conn, "C-SECRET", TICKET, "council",
                             "the council saw %s in a fixture" % token)
        saved = (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict, owner_rule.for_ticket)
        try:
            self._verdict_reads(closure_verdict, owner_rule)
            closure_record.is_current = lambda *a, **k: (True, "")
            closure_record.acceptance_text = lambda body, rule=None, **k: "The words."
            item_receipts.items_for = lambda g, t, rule=None: (
                {"ticket": t, "tree": "T", "items": [
                    {"item": "A1", "number": 1, "text": "the suite passes",
                     "proof": ["tests/test_alpha.py::test_one"],
                     "receipt": "R-1", "problem": None, "detail": None}]}, None)
            closure_verdict.assess = lambda conn, verdict_id: type(
                "Usable", (), {"usable": True, "verdict_id": verdict_id,
                               "codes": (), "sprint": "s2"})()
            import owner_channel
            page = owner_channel.done_page(governor, TICKET, self.Rec())
        finally:
            (closure_record.is_current, closure_record.acceptance_text,
             item_receipts.items_for, closure_verdict.assess,
             closure_verdict.latest_verdict, owner_rule.for_ticket) = saved
        self.assertTrue(page, "a foreign line refused the whole page")
        lines = page.splitlines()
        self.assertNotIn("- ACC-9: a forged acceptance item (open)", lines,
                         "a newline in a finding forged a page line")
        self.assertNotIn(chr(10) + "Answer with: DONE", page)
        long_line = [one for one in lines if one.startswith("- C-LONG")]
        self.assertTrue(long_line, lines)
        self.assertIn("(cut,", long_line[0], long_line[0])
        self.assertLessEqual(len(long_line[0]), 240, long_line[0])
        self.assertIn("[masked]", page)
        self.assertNotIn(token, page)

    def page_with(self, governor, *, acceptance="The words.", items=None):
        """`done_page`'s text with the record's reads patched to fixed values."""
        import closure_record
        import closure_verdict
        import item_receipts
        import owner_rule
        saved = (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict, owner_rule.for_ticket)
        try:
            self._verdict_reads(closure_verdict, owner_rule)
            closure_record.is_current = lambda *a, **k: (True, "")
            closure_record.acceptance_text = (lambda body, rule=None, **k:
                                              acceptance)
            item_receipts.items_for = lambda g, t, rule=None: (
                {"ticket": t, "tree": "T",
                 "items": items if items is not None else [
                     {"item": "A1", "number": 1, "text": "the suite passes",
                      "proof": ["tests/test_alpha.py::test_one"],
                      "receipt": "R-1", "problem": None, "detail": None}]},
                None)
            closure_verdict.assess = lambda conn, verdict_id: type(
                "Usable", (), {"usable": True, "verdict_id": verdict_id,
                               "codes": (), "sprint": "s2"})()
            import owner_channel
            return owner_channel.done_page(governor, TICKET, self.Rec())
        finally:
            (closure_record.is_current, closure_record.acceptance_text,
             item_receipts.items_for, closure_verdict.assess,
             closure_verdict.latest_verdict, owner_rule.for_ticket) = saved

    def test_19_the_owner_s_own_text_goes_out_whole(self):
        """r37: the text the owner approves is never cut -- acceptance, items,
        proofs, receipts and the commit go out whole."""
        governor = self._governor()
        long_item = "the item's own words " * 40          # 840 characters
        long_proof = ["tests/test_alpha.py::test_" + "x" * 400]
        long_receipt = "R-" + "r" * 300
        acceptance = ("line one of the acceptance\n" * 40).strip()
        page = self.page_with(governor, acceptance=acceptance, items=[
            {"item": "A1", "number": 1, "text": long_item,
             "proof": long_proof, "receipt": long_receipt,
             "problem": None, "detail": None}])
        self.assertTrue(page)
        self.assertIn(acceptance, page)
        self.assertIn(long_item.strip(), page)
        self.assertIn(long_proof[0], page)
        self.assertIn(long_receipt, page)
        self.assertIn("a" * 40, page)                     # the landed commit whole
        self.assertNotIn("(cut,", page)

    def test_20_a_foreign_side_text_is_cut_and_the_cut_is_stated(self):
        """r37: only a foreign side text is bounded, and the bound says how much."""
        import closure_store
        governor = self._governor()
        store = closure_store.ClosureStore(governor.store())
        store.record_finding(governor.store().connection(), "C-LONG", TICKET,
                             "council", "c" * 600)
        page = self.page_with(governor)
        line = [one for one in page.splitlines()
                if one.startswith("- C-LONG")]
        self.assertTrue(line, page)
        self.assertIn("(cut, 400 characters)", line[0], line[0])

    def test_21_a_page_over_the_tracker_s_limit_is_no_page_and_an_incident(self):
        """r37: over what the tracker takes there is no page -- refused by name,
        one incident opened -- never a shorter question."""
        import closing
        import contextlib
        import incidents_store
        import owner_channel
        governor = self._governor()
        too_long = "a" * (owner_channel.PAGE_LIMIT + 10)

        @contextlib.contextmanager
        def reads():
            import closure_record
            import closure_verdict
            import item_receipts
            import owner_rule
            saved = (closure_record.is_current, closure_record.acceptance_text,
                     item_receipts.items_for, closure_verdict.assess,
                     closure_verdict.latest_verdict, owner_rule.for_ticket)
            try:
                self._verdict_reads(closure_verdict, owner_rule)
                closure_record.is_current = lambda *a, **k: (True, "")
                closure_record.acceptance_text = (lambda body, rule=None, **k:
                                                  too_long)
                item_receipts.items_for = lambda g, t, rule=None: (
                    {"ticket": t, "tree": "T", "items": [
                        {"item": "A1", "number": 1, "text": "the suite passes",
                         "proof": ["tests/test_alpha.py::test_one"],
                         "receipt": "R-1", "problem": None, "detail": None}]},
                    None)
                closure_verdict.assess = lambda conn, verdict_id: type(
                    "Usable", (), {"usable": True, "verdict_id": verdict_id,
                                   "codes": (), "sprint": "s2"})()
                yield
            finally:
                (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict,
                 owner_rule.for_ticket) = saved

        with reads():
            text, why = owner_channel.done_page_or_why(governor, TICKET,
                                                      self.Rec())
            self.assertEqual((text, why), ("", "page_too_long"))
            self.assertEqual(closing._page(governor, TICKET, self.Rec()), "")
        rows = incidents_store.open_incidents(governor.store().connection())
        self.assertTrue([one for one in rows if str(one.get("target")) == TICKET],
                        rows)

    def page_with_or_why(self, governor, *, acceptance="The words."):
        import closure_record
        import closure_verdict
        import item_receipts
        import owner_rule
        saved = (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict, owner_rule.for_ticket)
        try:
            self._verdict_reads(closure_verdict, owner_rule)
            closure_record.is_current = lambda *a, **k: (True, "")
            closure_record.acceptance_text = (lambda body, rule=None, **k:
                                              acceptance)
            item_receipts.items_for = lambda g, t, rule=None: (
                {"ticket": t, "tree": "T", "items": [
                    {"item": "A1", "number": 1, "text": "the suite passes",
                     "proof": ["tests/test_alpha.py::test_one"],
                     "receipt": "R-1", "problem": None, "detail": None}]}, None)
            closure_verdict.assess = lambda conn, verdict_id: type(
                "Usable", (), {"usable": True, "verdict_id": verdict_id,
                               "codes": (), "sprint": "s2"})()
            import owner_channel
            return owner_channel.done_page_or_why(governor, TICKET, self.Rec())
        finally:
            (closure_record.is_current, closure_record.acceptance_text,
             item_receipts.items_for, closure_verdict.assess,
             closure_verdict.latest_verdict, owner_rule.for_ticket) = saved

    def test_22_masking_does_not_change_the_hash_the_owner_answers_with(self):
        """r37: a masked secret is stated, and the line's hash is the record's
        own -- taken at issuance over the unmasked text."""
        import done_ask
        governor = self._governor()
        token = "AKIA" + "".join("ABCDEFGHIJKLMNOP"[index] for index in range(16))
        page = self.page_with(governor,
                              acceptance="the fixture holds %s now" % token)
        self.assertIn("[masked]", page)
        self.assertNotIn(token, page)
        self.assertIn("taken over the unmasked text", page)
        self.assertEqual(self.Rec.record_hash, "d" * 64)
        self.assertIn(done_ask.done_line(TICKET, self.Rec.record_hash), page)

    def test_23_every_no_page_return_is_a_quiet_no_page(self):
        """r38: every early return of `done_page_or_why` is one pair.

        `closing._page` unpacks it, so a three-value return (two of them stood in
        the ruling-unreadable and the unproved-item paths) kills the tick with a
        ValueError. Each path, through closing's own call, answers "" and raises
        nothing.
        """
        import closing
        import closure_record
        import closure_verdict
        import item_receipts
        import owner_rule
        import owner_channel as channel
        governor = self._governor()

        def raiser(*a, **k):
            raise RuntimeError("the reader is down")

        def pick(value):
            return value if callable(value) else (lambda *a, **k: value)

        base = {
            "is_current": lambda *a, **k: (True, ""),
            "acceptance_text": lambda body, rule=None, **k: "The words.",
            "items_for": lambda g, t, rule=None: (
                {"ticket": t, "tree": "T", "items": [
                    {"text": "the suite passes", "proof": ["t::one"],
                     "receipt": "R-1"}]}, None),
            "assess": lambda conn, verdict_id: type(
                "V", (), {"usable": True, "verdict_id": verdict_id,
                          "sprint": "s2"})(),
            "latest": lambda conn, sprint: {"id": self.Rec.verdict_id},
            "for_ticket": lambda g, t, items: {"state": "none"},
            "parse": None,
            "closure": None,
            "council": None,
            "tracker": None,
            "record": self.Rec(),
        }

        def run(**over):
            values = dict(base, **over)
            saved = (closure_record.is_current,
                     closure_record.acceptance_text,
                     item_receipts.items_for, closure_verdict.assess,
                     closure_verdict.latest_verdict, owner_rule.for_ticket,
                     closure_record.parse_acceptance,
                     closure_record.ClosureRecord, channel._council_findings,
                     governor._raw_tracker)
            try:
                closure_record.is_current = pick(values["is_current"])
                closure_record.acceptance_text = pick(values["acceptance_text"])
                item_receipts.items_for = pick(values["items_for"])
                closure_verdict.assess = pick(values["assess"])
                closure_verdict.latest_verdict = pick(values["latest"])
                owner_rule.for_ticket = pick(values["for_ticket"])
                if values["parse"] is not None:
                    closure_record.parse_acceptance = pick(values["parse"])
                if values["closure"] is not None:
                    class Bad(object):
                        def __init__(self, *a, **k):
                            pass

                        def verbatim_rule(self, *a, **k):
                            raise RuntimeError("no rule")
                    closure_record.ClosureRecord = Bad
                if values["council"] is not None:
                    channel._council_findings = lambda g, t: values["council"]
                if values["tracker"] is not None:
                    class NoTracker(object):
                        def read_ticket(self, key):
                            raise RuntimeError("the tracker is down")
                    governor._raw_tracker = NoTracker()
                # exactly the unpacking closing's own call does: a three-value
                # return raises ValueError here, where the tick would die
                text, why = channel.done_page_or_why(governor, TICKET,
                                                     values["record"])
                return text, why, closing._page(governor, TICKET,
                                                values["record"])
            finally:
                (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict, owner_rule.for_ticket,
                 closure_record.parse_acceptance, closure_record.ClosureRecord,
                 channel._council_findings, governor._raw_tracker) = saved

        cases = [
            ("no record", {"record": None}),
            ("tracker unreadable", {"tracker": True}),
            ("acceptance unparsable", {"parse": raiser}),
            ("owner rule unreadable", {"for_ticket": {"state": "unreadable"}}),
            ("owner rule ambiguous", {"for_ticket": {"state": "ambiguous"}}),
            ("ruling unreadable", {"for_ticket": {"state": "found",
                                                 "ruling_id": "R-1"},
                                   "closure": True}),
            ("verdict unreadable", {"assess": raiser}),
            ("latest verdict unreadable", {"latest": raiser}),
            ("verdict not usable", {"assess": type(
                "U", (), {"usable": False, "verdict_id": "V-1",
                          "sprint": "s2"})()}),
            ("latest verdict moved", {"latest": {"id": "V-2"}}),
            ("record read fails", {"is_current": raiser}),
            ("record not current", {"is_current": (False, "the text moved")}),
            ("items unreadable", {"items_for": ({"ticket": TICKET}, "why")}),
            ("no items", {"items_for": ({"ticket": TICKET, "items": []}, None)}),
            ("item unproved", {"items_for": ({"ticket": TICKET, "items": [
                {"text": "x", "proof": [], "receipt": "R"}]}, None)}),
            ("acceptance text unreadable", {"acceptance_text": raiser}),
            ("council unreadable", {"council": ((), "unreadable")}),
            ("page too long", {"acceptance_text": "a" * (channel.PAGE_LIMIT + 1)}),
        ]
        for name, over in cases:
            with self.subTest(case=name):
                text, why, page = run(**over)
                self.assertEqual(text, "", name)
                self.assertEqual(page, "", name)

    def test_24_the_page_limit_is_one_character(self):
        """r38: exactly the tracker's limit is a page; one more is none."""
        import closing
        import owner_channel
        governor = self._governor()
        # the page is the parts around the acceptance text; size the text so the
        # joined page lands exactly on the limit, then one over it
        probe = self.page_with(governor, acceptance="x")
        fixed = len(probe) - 1
        fits = "x" * (owner_channel.PAGE_LIMIT - fixed)
        self.assertEqual(len(self.page_with(governor, acceptance=fits)),
                         owner_channel.PAGE_LIMIT)
        self.assertEqual(closing._page(governor, TICKET, self.Rec()), "")
        over = "x" * (owner_channel.PAGE_LIMIT - fixed + 1)
        self.assertEqual(self.page_with(governor, acceptance=over), "",
                         "a page over the limit was asked")

    def test_25_the_incident_is_opened_once_and_closed_when_the_page_fits(self):
        """r38: one incident per page that cannot fit, closed when it fits."""
        import closing
        import contextlib
        import incidents_store
        import owner_channel
        governor = self._governor()
        too_long = "a" * (owner_channel.PAGE_LIMIT + 1)

        @contextlib.contextmanager
        def sized(text):
            import closure_record
            import closure_verdict
            import item_receipts
            import owner_rule
            saved = (closure_record.is_current, closure_record.acceptance_text,
                     item_receipts.items_for, closure_verdict.assess,
                     closure_verdict.latest_verdict, owner_rule.for_ticket)
            try:
                self._verdict_reads(closure_verdict, owner_rule)
                closure_record.is_current = lambda *a, **k: (True, "")
                closure_record.acceptance_text = (lambda body, rule=None, **k:
                                                  text)
                item_receipts.items_for = lambda g, t, rule=None: (
                    {"ticket": t, "tree": "T", "items": [
                        {"item": "A1", "number": 1, "text": "the suite passes",
                         "proof": ["tests/test_alpha.py::test_one"],
                         "receipt": "R-1", "problem": None, "detail": None}]},
                    None)
                closure_verdict.assess = lambda conn, verdict_id: type(
                    "Usable", (), {"usable": True, "verdict_id": verdict_id,
                                   "codes": (), "sprint": "s2"})()
                yield
            finally:
                (closure_record.is_current, closure_record.acceptance_text,
                 item_receipts.items_for, closure_verdict.assess,
                 closure_verdict.latest_verdict,
                 owner_rule.for_ticket) = saved

        def open_rows():
            return [one for one in
                    incidents_store.open_incidents(
                        governor.store().connection())
                    if str(one.get("lane")) == closing.PAGE_INCIDENT_LANE
                    and str(one.get("target")) == TICKET]

        with sized(too_long):
            self.assertEqual(closing._page(governor, TICKET, self.Rec()), "")
            self.assertEqual(closing._page(governor, TICKET, self.Rec()), "")
        self.assertEqual(len(open_rows()), 1, open_rows())
        with sized("The words."):
            self.assertTrue(closing._page(governor, TICKET, self.Rec()))
        self.assertEqual(open_rows(), [], "the incident outlived the page that fits")

    def test_16_no_page_when_the_text_moved_or_an_item_is_unproved(self):
        import closure_record
        import closure_verdict
        import item_receipts
        import owner_rule
        governor = self._governor()
        saved = (closure_record.is_current, item_receipts.items_for,
                 closure_verdict.assess, closure_verdict.latest_verdict,
                 owner_rule.for_ticket)
        try:
            self._verdict_reads(closure_verdict, owner_rule)
            import owner_channel
            closure_verdict.assess = lambda conn, verdict_id: type(
                "Usable", (), {"usable": True, "verdict_id": verdict_id,
                               "codes": (), "sprint": "s2"})()
            closure_record.is_current = lambda *a, **k: (False, "text")
            self.assertEqual(owner_channel.done_page(governor, TICKET,
                                                     self.Rec()), "")
            closure_record.is_current = lambda *a, **k: (True, "")
            item_receipts.items_for = lambda g, t, rule=None: (
                {"ticket": t, "tree": "T", "items": [
                    {"item": "A1", "number": 1, "text": "x", "proof": ["p"],
                     "receipt": None, "problem": None, "detail": None}]}, None)
            self.assertEqual(owner_channel.done_page(governor, TICKET,
                                                     self.Rec()), "")
        finally:
            (closure_record.is_current, item_receipts.items_for,
             closure_verdict.assess, closure_verdict.latest_verdict,
             owner_rule.for_ticket) = saved


class PortAccount(unittest.TestCase):
    """The Jira port states its account; a declared one may only confirm it."""

    def setUp(self):
        # r24/r29: the adapter speaks the shipped REST v3 transport, and a seam
        # is accepted only in the fixture's selftest mode (the adapter's own
        # guard); the account tests only need `_myself` replaced
        import selftest_gate
        self._saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()

    def tearDown(self):
        import selftest_gate
        if self._saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = self._saved

    def _port(self, answer):
        import jira_double
        double = jira_double.JiraHttpDouble(
            jira_double.condition_world(), site="acme.atlassian.net")
        port = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent")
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
