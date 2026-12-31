#!/usr/bin/env python3
"""S4-O25: one comment's acts stand together, on their own lines (J-3, J-6).

J-3: every act line has its own id (the comment id and its line); all acts of
one comment are applied together or none is; and the **last** scope line of a
comment is the one that rules.

J-6: an edited act comment is a new act, named; an ADF body is text through the
adapter's own reader (`tracker_text.flatten`) and never breaks the tick.

Run: python -m unittest test_s4_o25_owner_stage -v
"""
import json
import sys
import unittest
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


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def build(self, **over):
        if not hasattr(self, "_gov") or self._gov is None:
            over.setdefault("project", self.project())
            self._gov = GovCase.governor(self, **over)
            self._gov._raw_tracker.author = MINE
        return self._gov

    @property
    def governor(self):
        return self.build()

    @property
    def register(self):
        return self.governor.register()

    def comment(self, body, comment_id="2001", author=OWNER, ticket=TICKET,
                at="2026-12-26T00:00:00"):
        self.governor._raw_tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), author, at, body=body, key=ticket))
        return "jira:comment:%s" % (comment_id,)

    def own_page(self):
        self.register.place_hold("PROJ-1", "wait for the owner",
                                 "jira:comment:500",
                                 [ifc.HoldPredicate("at_green", at_id="AT-1")])
        self.register.place_hold("ticket:PROJ-2", "another wait",
                                 "jira:comment:501",
                                 [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def scope_texts(self, governor):
        conn = governor.store().connection()
        return [row["text"] for row in conn.execute(
            "SELECT text FROM rulings WHERE kind='scope' ORDER BY rowid")]

    def hold_states(self, governor, scope="PROJ-1"):
        return [one.state for one in self.register.holds(scope=scope)]

    def verdict(self, changed):
        import closure_scope
        return closure_scope.dispatch_verdict(
            self.register, TICKET, scope_ruling=None, changed=list(changed))


class ScopeLines(Base):
    """J-3: the last scope line of a comment counts, and only it."""

    def test_two_scope_lines_write_one_ruling_and_the_last_counts(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment("SCOPE PROJ-1: core/**\nSCOPE PROJ-1: packages/**",
                     "2001")
        self.tick(governor)
        self.assertEqual(self.scope_texts(governor),
                         ["SCOPE PROJ-1: packages/**"])
        self.assertEqual(self.hold_states(governor), ["released"])
        self.assertEqual(self.verdict(["packages/x.py"])["scope"],
                         ["packages/**"])
        import closure_scope
        with self.assertRaises(closure_scope.ScopeRefused) as seen:
            self.verdict(["core/x.py"])
        self.assertEqual(seen.exception.code, closure_scope.SCOPE_OUTSIDE)

    def test_withdraw_then_scope_leaves_the_new_scope(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment("WITHDRAW SCOPE PROJ-1\nSCOPE PROJ-1: core/**", "2002")
        self.tick(governor)
        self.assertEqual(self.scope_texts(governor),
                         ["SCOPE PROJ-1: core/**"])
        self.assertEqual(self.hold_states(governor), ["released"])
        self.assertEqual(self.verdict(["core/x.py"])["scope"], ["core/**"])

    def test_scope_then_withdraw_leaves_the_scope_withdrawn(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment("SCOPE PROJ-1: core/**\nWITHDRAW SCOPE PROJ-1", "2003")
        self.tick(governor)
        self.assertEqual(self.scope_texts(governor),
                         ["WITHDRAW SCOPE PROJ-1"])
        self.assertEqual(self.hold_states(governor), ["released"])
        import closure_scope
        with self.assertRaises(closure_scope.ScopeRefused) as seen:
            self.verdict(["core/x.py"])
        self.assertEqual(seen.exception.code, closure_scope.SCOPE_WITHDRAWN)

    def test_a_comment_whose_last_scope_line_is_another_ticket_acts_on_none(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment("SCOPE PROJ-1: core/**\nSCOPE PROJ-2: docs/**", "2004")
        report = self.tick(governor)
        self.assertEqual(self.scope_texts(governor), [],
                         "the earlier scope line was written as an act")
        self.assertEqual(self.hold_states(governor), ["held"])
        refused = [one for one in report.owner.get("refused") or ()
                   if one.get("comment_id") == "2004"]
        self.assertTrue(refused, report.owner.get("refused"))
        self.assertEqual(refused[0].get("code"), "act_not_for_this_item",
                         refused[0])


class Edited(Base):
    """J-6: an edited act comment is a new act, named."""

    def test_an_edited_act_comment_is_a_new_act(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment("SCOPE PROJ-1: docs/a.md", "3001")
        self.tick(governor)
        self.assertEqual(self.scope_texts(governor), ["SCOPE PROJ-1: docs/a.md"])
        comments = governor._raw_tracker.comments[TICKET]
        for index, one in enumerate(comments):
            if str(one.comment_id) == "3001":
                comments[index] = ifc.Comment(
                    "3001", one.author_id, one.at,
                    body="WITHDRAW SCOPE PROJ-1", key=TICKET)
        report = self.tick(governor)
        self.assertEqual(self.scope_texts(governor)[-1],
                         "WITHDRAW SCOPE PROJ-1",
                         "the edited act was not read")
        edited = [one for one in report.owner.get("edited") or ()
                  if one.get("comment_id") == "3001"]
        self.assertTrue(edited, report.owner)
        import closure_scope
        with self.assertRaises(closure_scope.ScopeRefused) as seen:
            self.verdict(["docs/a.md"])
        self.assertEqual(seen.exception.code, closure_scope.SCOPE_WITHDRAWN)


class Adf(Base):
    """J-6: a Jira ADF body is text, through the tracker's own reader."""

    def adf(self, text, kind="paragraph"):
        return {"type": "doc", "content": [
            {"type": kind, "content": [
                {"type": "text", "text": text}]}]}

    def test_an_adf_body_never_breaks_the_tick(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment(self.adf("a word from another lane"), "4001",
                     author=MINE)
        report = self.tick(governor)          # a dict body used to abort the tick
        self.assertEqual(report.owner.get("state"), "read", report.owner)

    def test_an_owners_adf_act_is_read_as_its_line(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment(self.adf("SCOPE PROJ-1: packages/**"), "4002")
        report = self.tick(governor)
        self.assertEqual(self.scope_texts(governor),
                         ["SCOPE PROJ-1: packages/**"], report.owner)
        self.assertEqual(self.hold_states(governor), ["released"])


if __name__ == "__main__":
    unittest.main()
