#!/usr/bin/env python3
"""S4-O35 W-6 and W-7: the Done ask's one answer, and one release per comment.

W-6: an ask the governor put for **Done** is answered only by
`DONE <KEY> <hash>` (J-5c). `GO` or `LAND` on it answers nothing, closes
nothing and mints no `action="done"` grant.

W-7: one comment releases a hold once (J-3). A comment carrying both a release
line (`GO`/`LAND`) and a scope line releases the hold once and writes the
scope -- the second `release_hold` no longer rolls the whole comment back and
spends it for good.

Both nodes run the real `Governor.tick()`.

Run: python -m unittest test_s4_o35_owner_ask_hold -v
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
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"


def after_now():
    return (datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def build(self, **over):
        over.setdefault("project", self.project())
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        return governor

    def comment(self, governor, body, comment_id, author=OWNER, ticket=TICKET):
        governor._raw_tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), author, after_now(), body=body,
                        key=ticket))
        return "jira:comment:%s" % (comment_id,)

    def own_page(self, governor):
        self.governor_register(governor).place_hold(
            "PROJ-1", "wait for the owner", "jira:comment:500",
            [ifc.HoldPredicate("at_green", at_id="AT-1")])
        self.governor_register(governor).place_hold(
            "ticket:PROJ-2", "another wait", "jira:comment:501",
            [ifc.HoldPredicate("at_green", at_id="AT-2")])

    @staticmethod
    def governor_register(governor):
        return governor.register()

    def hold_states(self, governor, scope="PROJ-1"):
        return [one.state for one in governor.register().holds(scope=scope)]

    def scope_texts(self, governor):
        return [row["text"] for row in governor.store().connection().execute(
            "SELECT text FROM rulings WHERE kind='scope' ORDER BY rowid")]

    def grants(self, governor):
        return [dict(row) for row in governor.store().connection().execute(
            "SELECT id, scope, state, action_id FROM grants ORDER BY rowid")]

    def refused(self, report, comment_id):
        return [one for one in report.owner.get("refused") or ()
                if str(one.get("comment_id")) == str(comment_id)]


class DoneAsk(Base):
    """W-6: only DONE answers the Done ask."""

    def open_ask(self, governor):
        conn = governor.store().connection()
        thread = governor._raw_tracker.comments.setdefault(TICKET, [])
        thread.append(ifc.Comment("8001", MINE, "2026-12-26T00:00:00",
                                  body="the question", key=TICKET))
        governor.store().append(conn, ifc.Event(
            event_id="page:test:8001", kind="page", entity_type="page",
            entity_id="test:8001", at="2026-12-26T00:00:00",
            payload={"ticket": TICKET, "comment_id": "8001"}), 0)
        governor.store().append(conn, ifc.Event(
            event_id="done_ask_gate:%s:%s:1" % (TICKET, "d" * 12),
            kind="decision", entity_type="done_ask_gate", entity_id=TICKET,
            at="2026-12-26T00:00:00",
            payload={"state": "open", "ticket": TICKET,
                     "record_hash": "d" * 64, "occurrence": 1,
                     "question": "q-1", "comment_id": "8001",
                     "asked_by": "DoneGate.ask",
                     "at": "2026-12-26T00:00:00"}), 0)
        conn.commit()

    def ask_ids(self, governor):
        import owner_channel
        return [one["id"] for one in owner_channel.ask_items(governor)]

    def test_land_on_a_done_ask_answers_nothing(self):
        governor = self.build()
        self.open_ask(governor)
        self.comment(governor, "LAND PROJ-1: wait for perf signoff", "8002")
        report = self.tick(governor)
        self.assertIn("ask:q-1", self.ask_ids(governor),
                      "a LAND line answered the Done ask")
        self.assertEqual(self.grants(governor), [],
                         "a LAND line minted a grant without DONE")
        self.assertEqual(self.refused(report, "8002")[0].get("code"),
                         "act_not_for_this_item", report.owner)

    def test_go_on_a_done_ask_answers_nothing(self):
        governor = self.build()
        self.open_ask(governor)
        self.comment(governor, "GO PROJ-1", "8003")
        report = self.tick(governor)
        self.assertIn("ask:q-1", self.ask_ids(governor),
                      "a GO line answered the Done ask")
        self.assertEqual(self.grants(governor), [],
                         "a GO line minted a grant without DONE")


class OneRelease(Base):
    """W-7: one comment releases a hold once."""

    def test_go_and_scope_release_once_and_write_the_scope(self):
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)                    # the holds' pages
        self.comment(governor, "GO PROJ-1\nSCOPE PROJ-1: core/**", "2101")
        report = self.tick(governor)
        self.assertEqual(self.hold_states(governor), ["released"],
                         (report.owner, self.hold_states(governor)))
        self.assertEqual(self.scope_texts(governor), ["SCOPE PROJ-1: core/**"],
                         report.owner)
        self.assertEqual(self.refused(report, "2101"), [], report.owner)
        self.assertEqual([one.get("done") for one in report.owner["acts"]],
                         ["hold_released"], report.owner["acts"])

    def test_land_and_scope_release_once_and_write_the_scope(self):
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)
        self.comment(governor, "LAND PROJ-1: wait for perf\n"
                               "SCOPE PROJ-1: core/**", "2201")
        report = self.tick(governor)
        self.assertEqual(self.hold_states(governor), ["released"],
                         (report.owner, self.hold_states(governor)))
        self.assertEqual(self.scope_texts(governor), ["SCOPE PROJ-1: core/**"],
                         report.owner)
        self.assertEqual(self.refused(report, "2201"), [], report.owner)


if __name__ == "__main__":
    unittest.main()
