#!/usr/bin/env python3
"""S4-O33 — the owner's merge exception, issued as one line on the PR (AUT-1#2).

Nothing shipped could ISSUE the one-time merge exception: a grant of scope
`merge:<repo>#<n>@<head>` had to be made by hand. This file runs the owner's new
line through the shipped `Governor.tick()` over the fake adapter family, on the
pull request's own item:

    GRANT MERGE #<n> <full head sha> UNTIL <time with zone>
    WITHDRAW GRANT MERGE #<n>

The line records and activates one grant, source = that comment, expiry as
written (in the store's one spelling), and is refused when the time is missing,
past or further away than the grants' own upper limit (`owner_channel.
GRANT_TTL_SECONDS`, 24 h -- the plan's 24 h grant, 4.3 S2 / 5 #60), when the head
is not the pull request's head now, or when its base is `main` by
`refs.declared`. An agent's comment, a quote and an edited comment do nothing; a
crash inside the grant leaves nothing twice; a code host that cannot be read
leaves the line unread and named.

Run: python -m unittest test_s4_o33_merge_grant -v
"""
import json
import hashlib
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
CODE_OWNER = "acct-code-owner"
BASE = adapter_doubles.BASE_REF
HEAD_REF = "step/lane-a"
REPO = "org/name"
HEAD2 = "b" * 40


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", owner=OWNER)
        body["code"] = dict(body["code"], host="bitbucket", repo=REPO,
                            owner=CODE_OWNER)
        return body

    def build(self, base=BASE, **over):
        over.setdefault("project", self.project())
        over.setdefault("fake_tracker", str(self.roots.tmp / "tracker.json"))
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        host = governor._raw_code_host
        host.identity = lambda *args, **kwargs: MINE
        host.refs[base] = adapter_doubles.BASE_SHA
        host.refs[HEAD_REF] = adapter_doubles.HEAD_SHA
        self.number = host.open_pr(HEAD_REF, base, "a step PR", "body",
                                   "bvh:pr:1")
        view = host.pr_state(self.number)
        self.head = view.head_sha
        conn = governor.store().connection()
        governor.store().append(conn, ifc.Event(
            event_id="done_ask:%s:1" % TICKET, kind="decision",
            entity_type="done_ask", entity_id=TICKET,
            at="2026-12-31T00:00:00",
            payload={"state": "open", "ticket": TICKET, "lane": "s7a/lane-a",
                     "repo": REPO, "pr": self.number,
                     "acceptance_hash": hashlib.sha256(
                         b"the body").hexdigest(),
                     "at": "2026-12-31T00:00:00"}), 0)
        conn.commit()
        return governor

    @staticmethod
    def after_now():
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def future(hours):
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def comment(self, governor, body, comment_id, author=CODE_OWNER, at=None):
        host = governor._raw_code_host
        host.comments.setdefault(self.number, []).append(
            ifc.Comment(str(comment_id), author, at or self.after_now(),
                        body=body, key=str(self.number)))
        return "bitbucket:comment:%s" % (comment_id,)

    def edit(self, governor, comment_id, body):
        host = governor._raw_code_host
        thread = host.comments[self.number]
        for index, one in enumerate(thread):
            if str(one.comment_id) == str(comment_id):
                thread[index] = ifc.Comment(str(comment_id), one.author_id,
                                            one.at, body=body,
                                            key=str(self.number))
                return
        raise AssertionError("no comment %s to edit" % (comment_id,))

    def grants(self, governor):
        rows = governor.store().connection().execute(
            "SELECT id, scope, state, source_id, expires_at, consumed_at "
            "FROM grants ORDER BY rowid").fetchall()
        return [dict(row) for row in rows]

    def grant_events(self, governor, state_to):
        return governor.store().connection().execute(
            "SELECT payload FROM events WHERE entity_type='grant' AND "
            "state_to=? ORDER BY seq", (state_to,)).fetchall()

    def refused_codes(self, report):
        return [one.get("code") for one in report.owner.get("refused") or ()]

    def line(self, head=None, until=None, number=None):
        return "GRANT MERGE #%s %s UNTIL %s" % (
            self.number if number is None else number,
            self.head if head is None else head,
            self.future(10) if until is None else until)


class Issue(Base):
    def test_the_owner_issues_one_merge_grant_on_the_pull_requests_item(self):
        governor = self.build()
        expiry = self.future(10)
        self.comment(governor, self.line(until=expiry), "9001")
        report = self.tick(governor)
        rows = self.grants(governor)
        self.assertEqual(len(rows), 1, (rows, report.owner))
        self.assertEqual(rows[0]["scope"],
                         "merge:%s#%d@%s" % (REPO, self.number, self.head))
        self.assertEqual(rows[0]["state"], "active")
        self.assertEqual(rows[0]["source_id"], "bitbucket:comment:9001")
        self.assertEqual(rows[0]["expires_at"], expiry[:-1],
                         "the expiry is not the instant the owner wrote")
        self.assertEqual(len(self.grant_events(governor, "active")), 1)
        self.tick(governor)                      # the same line acts once
        self.assertEqual(len(self.grants(governor)), 1)

    def test_withdraw_grant_merge_ends_it(self):
        governor = self.build()
        self.comment(governor, self.line(), "9001")
        self.tick(governor)
        self.assertEqual(self.grants(governor)[0]["state"], "active")
        self.comment(governor, "WITHDRAW GRANT MERGE #%d" % (self.number,),
                     "9002")
        self.tick(governor)
        rows = self.grants(governor)
        self.assertEqual(rows[0]["state"], "revoked")
        self.assertEqual(len(self.grant_events(governor, "revoked")), 1)
        self.comment(governor, "WITHDRAW GRANT MERGE #%d" % (self.number,),
                     "9003")
        report = self.tick(governor)
        self.assertIn("grant_missing", self.refused_codes(report), report.owner)
        self.assertEqual(self.grants(governor)[0]["state"], "revoked")


class Refusals(Base):
    def test_the_head_the_base_and_the_expiry_are_held_to_their_rules(self):
        governor = self.build()
        self.comment(governor, self.line(head=HEAD2), "9001")
        self.comment(governor, self.line(until="2020-01-01T00:00:00Z"), "9002")
        self.comment(governor, self.line(until=self.future(25)), "9003")
        self.comment(governor, "GRANT MERGE #%d %s"
                     % (self.number, self.head), "9004")
        self.comment(governor, self.line(until="2030-01-01T00:00:00"), "9005")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [],
                         "a refused line issued a grant")
        codes = self.refused_codes(report)
        self.assertEqual(codes.count("request_invalid"), 5, report.owner)

    def test_a_base_of_main_is_refused(self):
        governor = self.build(base="main")
        self.comment(governor, self.line(), "9101")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [])
        self.assertIn("request_invalid", self.refused_codes(report),
                      report.owner)

    def test_an_agents_comment_a_quote_and_an_edited_comment_do_nothing(self):
        governor = self.build()
        self.comment(governor, self.line(), "9201", author=MINE)
        self.comment(governor, "> " + self.line(), "9202")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [],
                         "an agent's comment or a quote issued a grant")
        self.assertTrue(report.owner["relayed"], report.owner)
        self.assertTrue(report.owner["unclear"], report.owner)

        self.comment(governor, self.line(), "9203")
        self.tick(governor)
        self.assertEqual(len(self.grants(governor)), 1)
        self.edit(governor, "9203", self.line(until=self.future(20)))
        report = self.tick(governor)
        self.assertEqual(len(self.grants(governor)), 1,
                         "an edited comment issued a second grant")
        self.assertIn("request_invalid", self.refused_codes(report),
                      report.owner)

    def test_an_unreadable_pull_request_holds_the_line_and_names_it(self):
        governor = self.build()
        host = governor._raw_code_host
        readable = host.pr_state
        read_comments = host.read_pr_comments

        def unreadable(number):
            raise RuntimeError("the code host is down")

        host.pr_state = unreadable
        host.read_pr_comments = lambda number: list(
            host.comments.get(number, []))
        self.comment(governor, self.line(), "9301")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [])
        refused = [one for one in report.owner["refused"]
                   if one.get("code") == "adapter_unknown"]
        self.assertEqual(len(refused), 1, report.owner)
        self.assertIn("#%d" % (self.number,), refused[0].get("detail") or "")
        host.pr_state = readable
        host.read_pr_comments = read_comments
        self.tick(governor)                      # the line is still unread
        self.assertEqual(len(self.grants(governor)), 1,
                         "the held line was never read")


class Crash(Base):
    def test_a_crash_inside_the_grant_leaves_nothing_twice_and_the_second_tick_issues_once(self):
        governor = self.build()
        self.comment(governor, self.line(), "9401")
        original = grant_register.AuthorityRegister.activate_grant

        def killed(this, *arguments, **options):
            answer = original(this, *arguments, **options)
            raise KeyboardInterrupt("killed inside the grant")

        grant_register.AuthorityRegister.activate_grant = killed
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.tick(governor)
        finally:
            grant_register.AuthorityRegister.activate_grant = original
        self.assertEqual(self.grants(governor), [],
                         "the crash left a grant behind")

        self.tick(governor)                      # the comment is still unread
        rows = self.grants(governor)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["state"], "active")
        self.tick(governor)
        self.assertEqual(len(self.grants(governor)), 1,
                         "the second tick issued the grant twice")


if __name__ == "__main__":
    unittest.main()
