#!/usr/bin/env python3
"""S4-O47 AK-3: an edited comment grants nothing, and an undeclared base is
refused once.

The review's AK-3 on `step/S4-O35`:

  (a) the edited-comment guard was bypassed by editing a comment that had been
      *read* (prose) or *refused* before -- `_spent_state` looked only at spent
      acts, never at seen text -- and the edit time was never asked of the
      host's comment itself;
  (b) an undeclared pull-request base (`MAIN`, `integration/other`, a prefixed
      target) raised `ValueError: 'ref_unknown' is not a documented refusal
      code`, so the comment was never marked read and the owner's line was
      refused for ever.

The lead's rules: an edited comment is one whose edit time is not its creation
time, asked of the host's comment itself, seen before or not; a base the target
does not declare gets one refusal, once.

Run: python -m unittest test_s4_o47_edited_comment -v
"""
import hashlib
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
HEAD_REF = "step/s7a/lane-a"
REPO = "org/name"


def after_now(hours=1):
    return (datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")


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
        over.setdefault("anchor_issue", TICKET)
        over.setdefault("anchor_author", MINE)
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        host = governor._raw_code_host
        host.identity = lambda *args, **kwargs: MINE
        host.refs[base] = adapter_doubles.BASE_SHA
        host.refs[HEAD_REF] = adapter_doubles.HEAD_SHA
        self.number = host.open_pr(HEAD_REF, base, "a step PR", "body",
                                   "bvh:pr:1")
        self.head = host.pr_state(self.number).head_sha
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

    def comment(self, governor, body, comment_id, author=CODE_OWNER, at=None):
        host = governor._raw_code_host
        host.comments.setdefault(self.number, []).append(
            ifc.Comment(str(comment_id), author, at or after_now(),
                        body=body, key=str(self.number)))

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
        return [dict(row) for row in governor.store().connection().execute(
            "SELECT id, scope, state FROM grants ORDER BY rowid")]

    def refused(self, report, comment_id):
        return [one for one in report.owner.get("refused") or ()
                if str(one.get("comment_id")) == str(comment_id)]

    def line(self, until=None):
        return "GRANT MERGE #%d %s UNTIL %s" % (
            self.number, self.head, until or (after_now(10) + "Z"))


class SeenBefore(Base):
    """AK-3(a): a comment read (or refused) before and edited after grants nothing."""

    def test_a_prose_comment_edited_into_a_grant_grants_nothing(self):
        governor = self.build()
        self.comment(governor, "Let me check this PR first.", "9501")
        first = self.tick(governor)
        self.assertTrue([one for one in first.owner.get("unclear") or ()
                         if one.get("comment_id") == "9501"], first.owner)
        self.edit(governor, "9501", self.line())
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [],
                         "an edited comment issued a grant")
        refused = self.refused(report, "9501")
        self.assertTrue(refused, report.owner)
        self.assertEqual(refused[0].get("code"), "request_invalid", refused[0])

    def test_a_refused_comment_edited_into_a_grant_grants_nothing(self):
        governor = self.build()
        self.comment(governor, "GRANT MERGE #%d %s UNTIL %s"
                     % (self.number, "b" * 40, after_now(10) + "Z"), "9503")
        first = self.tick(governor)
        self.assertTrue(self.refused(first, "9503"), first.owner)
        self.edit(governor, "9503", self.line())
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [],
                         "an edited refused comment issued a grant")
        self.assertTrue(self.refused(report, "9503"), report.owner)


class EditedAtTheHost(unittest.TestCase):
    """AK-3(a): the edit time is asked of the host's comment, seen before or not."""

    def test_a_comment_edited_before_its_first_read_grants_nothing(self):
        import test_s4_o47_merge_owner_to_approval as bed
        case = bed.OwnerLineToApproval(
            "test_github_owner_merge_grant_becomes_an_approval")
        case.setUp()
        try:
            one, number, head, checkout = case.make_world("bitbucket")
            case.ticket(number=number)
            project_path = case.write_project("bitbucket")
            import subprocess
            tree = subprocess.run(
                [bed.gov_kit.real_git(), "rev-parse", head + "^{tree}"],
                cwd=checkout, check=True, capture_output=True, text=True,
                timeout=300).stdout.strip()
            case.receipt(tree)
            governor = case.governor_for(one, "bitbucket", project_path,
                                        checkout=checkout)
            register = governor.register()
            register.record_ruling(ifc.Ruling(
                ruling_id="ruling-o47-scope", kind="scope",
                text=bed.SCOPE_TEXT, text_hash="",
                source_id="jira:comment:700", author_kind="owner"))
            made = after_now(1)
            line = "GRANT MERGE #%d %s UNTIL %s" % (number, head,
                                                    after_now(10) + "Z")
            # the platform states both stamps: written, then edited before the
            # first tick ever read it
            one.comments[number].append(
                {"id": 9601, "content": {"raw": line},
                 "created_on": made, "updated_on": after_now(2),
                 "user": {"account_id": bed.CODE_OWNER["bitbucket"],
                          "nickname": "owner"}})
            report = governor.run_tick()
            grants = [dict(row) for row in governor.store().connection().execute(
                "SELECT id, scope, state FROM grants ORDER BY rowid")]
            self.assertEqual(grants, [], "an edited-before-read comment granted")
            refused = [one_ for one_ in report.owner.get("refused") or ()
                       if str(one_.get("comment_id")) == "9601"]
            self.assertTrue(refused, report.owner)
            self.assertEqual(refused[0].get("code"), "request_invalid",
                             refused[0])
        finally:
            case.doCleanups()


class UndeclaredBase(Base):
    """AK-3(b): a base the project does not declare is refused once, then read."""

    def test_an_undeclared_base_is_refused_once(self):
        governor = self.build(base="MAIN")
        self.comment(governor, self.line(), "9801")
        first = self.tick(governor)
        refused = self.refused(first, "9801")
        self.assertTrue(refused, first.owner)
        self.assertEqual(refused[0].get("code"), "request_invalid", refused[0])
        self.assertEqual(self.grants(governor), [])
        second = self.tick(governor)
        self.assertEqual(self.refused(second, "9801"), [],
                         "the same undeclared base was refused twice")
        self.assertEqual(self.grants(governor), [])


if __name__ == "__main__":
    unittest.main()
