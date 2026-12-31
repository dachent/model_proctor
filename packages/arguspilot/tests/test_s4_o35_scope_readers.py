#!/usr/bin/env python3
"""S4-O35 W-3: which item reads SCOPE is decided per channel, and by what it takes.

A pull request's item (`code_host`) reads the PR's own thread, never the
ticket's; an incident item reads the page ticket's thread but takes only CLOSE.
Neither may hide the ticket's tracker reader (J-5): a tracked ticket with no
reader that takes SCOPE/WITHDRAW still gets its `scope:<ticket>` item, and an
item that cannot take a SCOPE line naming its own ticket leaves that line to the
reader that can -- no `act_not_for_this_item`, no page, no spent line.

The nodes are the real `Governor.tick()`; the red is the owner's scope change
silently dropped (a PR or an incident on the ticket is open).

Run: python -m unittest test_s4_o35_scope_readers -v
"""
import json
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
import incidents_store  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"
CODE_OWNER = "acct-code-owner"
BASE = adapter_doubles.BASE_REF
HEAD_REF = "step/lane-a"
LANE = "s7a/lane-a"
INCIDENT = "INC-20261226-0001"


def after_now():
    return (datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", owner=OWNER)
        body["code"] = dict(body["code"], host="bitbucket", owner=CODE_OWNER)
        return body

    def build(self, **over):
        over.setdefault("project", self.project())
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        host = governor._raw_code_host
        host.identity = lambda *args, **kwargs: MINE
        host.refs[BASE] = adapter_doubles.BASE_SHA
        host.refs[HEAD_REF] = adapter_doubles.HEAD_SHA
        return governor

    def own_page(self, governor):
        """A page of the governor's own on another ticket: its account is read."""
        governor.register().place_hold(
            "ticket:PROJ-2", "another wait", "jira:comment:501",
            [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def comment(self, governor, body, comment_id, ticket=TICKET):
        governor._raw_tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), OWNER, after_now(), body=body,
                        key=ticket))
        return "jira:comment:%s" % (comment_id,)

    def scope_ruling(self, governor, text="SCOPE PROJ-1: docs/**",
                     ruling_id="SCOPE-1"):
        return governor.register().record_ruling(ifc.Ruling(
            ruling_id=ruling_id, kind="scope", text=text, text_hash="",
            source_id="jira:comment:701", author_kind="owner",
            created_at="2026-12-20T09:00:00"))

    def open_pr(self, governor):
        number = governor._raw_code_host.open_pr(
            HEAD_REF, BASE, "a step PR", "body", "bvh:pr:1")
        conn = governor.store().connection()
        governor.store().append(conn, ifc.Event(
            event_id="done_ask:%s:1" % TICKET, kind="decision",
            entity_type="done_ask", entity_id=TICKET,
            at="2026-12-31T00:00:00",
            payload={"state": "open", "ticket": TICKET, "lane": LANE,
                     "repo": "org/name", "pr": number,
                     "at": "2026-12-31T00:00:00"}), 0)
        conn.commit()
        return number

    def open_incident(self, governor):
        conn = governor.store().connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            incidents_store.open_incident(conn, INCIDENT, LANE, TICKET,
                                          ["synthetic_scan"],
                                          at="2026-12-26T00:00:00")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def scope_texts(self, governor):
        return [row["text"] for row in governor.store().connection().execute(
            "SELECT text FROM rulings WHERE kind='scope' ORDER BY rowid")]

    def newest(self, governor):
        import closure_scope
        return closure_scope.newest_scope_ruling(governor.register(), TICKET)

    def refused(self, report):
        return [one for one in report.owner.get("refused") or ()]


class OpenPullRequest(Base):
    """W-3(a): an open PR's item reads the PR, never the ticket's thread."""

    def test_a_withdraw_on_the_watched_ticket_is_read_with_a_pr_open(self):
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)                    # the hold's page: the account
        self.scope_ruling(governor)
        self.comment(governor, "WITHDRAW SCOPE PROJ-1", "8001")
        self.open_pr(governor)                 # the lane's read-back, before this tick
        report = self.tick(governor)
        import closure_scope
        with self.assertRaises(closure_scope.ScopeRefused) as seen:
            self.newest(governor)
        self.assertEqual(seen.exception.code, closure_scope.SCOPE_WITHDRAWN,
                         (seen.exception, report.owner))
        self.assertIn("WITHDRAW SCOPE PROJ-1", self.scope_texts(governor),
                      report.owner)


class OpenIncident(Base):
    """W-3(b): an incident on the page ticket does not hide the scope reader."""

    def test_a_scope_on_the_page_ticket_is_read_with_an_incident_open(self):
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)
        self.open_incident(governor)
        self.tick(governor)                    # the incident's page
        self.comment(governor, "SCOPE PROJ-1: core/**", "8101")
        report = self.tick(governor)
        self.assertEqual(self.newest(governor)["text"],
                         "SCOPE PROJ-1: core/**", report.owner)
        refused = [one for one in self.refused(report)
                   if str(one.get("comment_id")) == "8101"]
        self.assertEqual(refused, [], report.owner)


class OperatorActs(Base):
    """W-5(a): the operator verbs' lines are read by the spool, not by the stage."""

    def test_operator_verb_lines_on_a_watched_ticket_are_left_alone(self):
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)                    # the hold's page: the account
        self.comment(governor, "DECIDE G-1 active\nRESOLVE RC-1 relay-a\n"
                               "MET DEF-1: build-42 green", "8201")
        report = self.tick(governor)
        refused = [one for one in self.refused(report)
                   if str(one.get("comment_id")) == "8201"]
        self.assertEqual(refused, [], report.owner)
        pages = [one for one in (report.pages or ())
                 if one.get("code") == "owner_refused"]
        self.assertEqual(pages, [], report.pages)


class PlainProse(Base):
    """W-5(b): the owner's ordinary words are no reason for an answer."""

    def test_a_prose_comment_on_a_watched_ticket_is_not_answered(self):
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)
        self.comment(governor, "Thanks, I will review the PR tomorrow morning.",
                     "8301")
        report = self.tick(governor)
        written = [one for one in governor._raw_tracker.comments.get(TICKET, [])
                   if "bvh:ownerchan:" in (getattr(one, "body", "") or "")]
        self.assertEqual(written, [], [one.body for one in written])
        self.assertEqual(list(report.owner.get("told") or ()), [], report.owner)


if __name__ == "__main__":
    unittest.main()
