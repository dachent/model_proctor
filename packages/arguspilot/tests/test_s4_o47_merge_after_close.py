#!/usr/bin/env python3
"""S4-O47 AK-11: a merge grant is issued only while its pull request is open, and
one reader of the UNTIL time.

The review's AK-11 note: `owner_channel._merge_grant` never asked
`pr_words.is_open(view.state)`, so an owner's `GRANT MERGE` on a `MERGED` pull
request issued an active grant; and `_merge_moment` refused `+0000` (no colon)
while the owner channel's one time reader (`_moment`) accepts it -- two readers
of one time, disagreeing.

The lead's rule: a closed or merged pull request gets no grant, and the UNTIL
stamp is read by the one reader. Both nodes run the real `Governor.tick()`.

Run: python -m unittest test_s4_o47_merge_after_close -v
"""
import dataclasses
import hashlib  # noqa: E402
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
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"
CODE_OWNER = "acct-code-owner"
BASE = adapter_doubles.BASE_REF
HEAD_REF = "step/lane-a"
REPO = "org/name"


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", owner=OWNER)
        body["code"] = dict(body["code"], host="bitbucket", repo=REPO,
                            owner=CODE_OWNER)
        return body

    def build(self, state="open", **over):
        over.setdefault("project", self.project())
        over.setdefault("fake_tracker", str(self.roots.tmp / "tracker.json"))
        over.setdefault("anchor_issue", TICKET)
        over.setdefault("anchor_author", MINE)
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        host = governor._raw_code_host
        host.identity = lambda *args, **kwargs: MINE
        host.refs[BASE] = adapter_doubles.BASE_SHA
        host.refs[HEAD_REF] = adapter_doubles.HEAD_SHA
        self.number = host.open_pr(HEAD_REF, BASE, "a step PR", "body",
                                   "bvh:pr:1")
        if state != "open":
            host.prs[self.number] = dataclasses.replace(
                host.prs[self.number], state=state)
        self.head = host.pr_state(self.number).head_sha
        # the lane's completion read-back names the pull request, so the owner's
        # item stands even when the platform no longer lists it (a merged one)
        conn = governor.store().connection()
        governor.store().append(conn, ifc.Event(
            event_id="done_ask:%s:1" % TICKET, kind="decision",
            entity_type="done_ask", entity_id=TICKET,
            at="2026-12-31T00:00:00",
            payload={"state": "open", "ticket": TICKET, "lane": "s7a/lane-a",
                     "repo": REPO, "pr": self.number,
                     "acceptance_hash": hashlib.sha256(
                         b"body").hexdigest(),
                     "at": "2026-12-31T00:00:00"}), 0)
        conn.commit()
        return governor

    @staticmethod
    def future(hours):
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def after_now():
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")

    def comment(self, governor, body, comment_id):
        host = governor._raw_code_host
        host.comments.setdefault(self.number, []).append(
            ifc.Comment(str(comment_id), CODE_OWNER,
                                        self.after_now(), body=body,
                                        key=str(self.number)))

    def grants(self, governor):
        return [dict(row) for row in governor.store().connection().execute(
            "SELECT id, scope, state, expires_at FROM grants ORDER BY rowid")]

    def refused_codes(self, report):
        return [one.get("code") for one in report.owner.get("refused") or ()]

    def line(self, until=None):
        return "GRANT MERGE #%d %s UNTIL %s" % (
            self.number, self.head, until or self.future(10))


class Closed(Base):
    """AK-11: a closed or merged pull request takes no grant."""

    def test_a_merged_pull_request_gets_no_grant(self):
        governor = self.build(state="merged")
        self.comment(governor, self.line(), "9201")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [],
                         "a merged pull request got a merge grant")
        self.assertIn("request_invalid", self.refused_codes(report),
                      report.owner)

    def test_a_declined_pull_request_gets_no_grant(self):
        governor = self.build(state="declined")
        self.comment(governor, self.line(), "9202")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [],
                         "a declined pull request got a merge grant")
        self.assertIn("request_invalid", self.refused_codes(report),
                      report.owner)


class UntilReader(Base):
    """AK-11: the UNTIL stamp is read by the owner channel's one time reader."""

    def test_a_plus_0000_stamp_is_the_same_instant_as_plus_00_00(self):
        governor = self.build()
        no_colon = (datetime.now(timezone.utc) + timedelta(hours=10)).strftime(
            "%Y-%m-%dT%H:%M:%S+0000")
        self.comment(governor, self.line(until=no_colon), "9301")
        report = self.tick(governor)
        rows = self.grants(governor)
        self.assertEqual(len(rows), 1, (rows, report.owner))
        self.assertEqual(rows[0]["expires_at"], no_colon[:19],
                         "the +0000 stamp was read as another instant")
        self.assertEqual(self.refused_codes(report), [], report.owner)

    def test_a_stamp_with_no_zone_is_still_refused(self):
        governor = self.build()
        self.comment(governor, self.line(until="2030-01-01T00:00:00"), "9302")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [], report.owner)
        self.assertIn("request_invalid", self.refused_codes(report),
                      report.owner)


if __name__ == "__main__":
    unittest.main()
