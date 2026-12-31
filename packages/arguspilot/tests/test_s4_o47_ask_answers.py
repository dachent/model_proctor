#!/usr/bin/env python3
"""S4-O47 AK-6: a Done ask is answered only by DONE with the asked record's hash.

The review's W-6 residual: `WAIVE <KEY> <anything>` closed the Done ask and minted
an `action="done"` grant (its options are empty, so nothing is compared), and
`DONE <KEY> <wrong hash>` closed it without the asked record's hash. The lead's
rule: an act belongs to the kinds of item it is written for, WAIVE never answers
a Done ask, and DONE only with the asked record's hash.

Both nodes run the real `Governor.tick()` over the fake adapter family: an open
`done_ask_gate` row (`record_hash = "d" * 64`) and the owner's line on the
ticket's thread.

Run: python -m unittest test_s4_o47_ask_answers -v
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

    def open_ask(self, governor, record_hash="d" * 64):
        conn = governor.store().connection()
        thread = governor._raw_tracker.comments.setdefault(TICKET, [])
        thread.append(ifc.Comment("8001", MINE, "2026-12-26T00:00:00",
                                  body="the question", key=TICKET))
        governor.store().append(conn, ifc.Event(
            event_id="page:test:8001", kind="page", entity_type="page",
            entity_id="test:8001", at="2026-12-26T00:00:00",
            payload={"ticket": TICKET, "comment_id": "8001"}), 0)
        governor.store().append(conn, ifc.Event(
            event_id="done_ask_gate:%s:%s:1" % (TICKET, record_hash[:12]),
            kind="decision", entity_type="done_ask_gate", entity_id=TICKET,
            at="2026-12-26T00:00:00",
            payload={"state": "open", "ticket": TICKET,
                     "record_hash": record_hash, "occurrence": 1,
                     "question": "q-1", "comment_id": "8001",
                     "asked_by": "DoneGate.ask",
                     "at": "2026-12-26T00:00:00"}), 0)
        conn.commit()

    def ask_ids(self, governor):
        import owner_channel
        return [one["id"] for one in owner_channel.ask_items(governor)]

    def grants(self, governor):
        return [dict(row) for row in governor.store().connection().execute(
            "SELECT id, scope, state, action_id FROM grants ORDER BY rowid")]

    def refused(self, report, comment_id):
        return [one for one in report.owner.get("refused") or ()
                if str(one.get("comment_id")) == str(comment_id)]


class WaiveCannotAnswer(Base):
    """AK-6(a): WAIVE closes nothing and mints nothing on a Done ask."""

    def test_a_waive_on_the_done_ask_leaves_it_open_and_mints_nothing(self):
        governor = self.build()
        self.open_ask(governor)
        self.comment(governor, "WAIVE %s item-1" % TICKET, "8004")
        report = self.tick(governor)
        self.assertIn("ask:q-1", self.ask_ids(governor),
                      "a WAIVE line answered the Done ask")
        self.assertEqual(self.grants(governor), [],
                         "a WAIVE line minted a grant")
        refused = self.refused(report, "8004")
        self.assertTrue(refused, report.owner)
        self.assertEqual(refused[0].get("code"), "act_not_for_this_item",
                         refused[0])


class DoneHashOnly(Base):
    """AK-6(b): DONE with another record's hash closes nothing."""

    def test_a_done_with_a_wrong_hash_leaves_the_ask_open(self):
        governor = self.build()
        self.open_ask(governor, record_hash="d" * 64)
        self.comment(governor, "DONE %s %s" % (TICKET, "0" * 64), "8005")
        report = self.tick(governor)
        self.assertIn("ask:q-1", self.ask_ids(governor),
                      "a wrong-hash DONE closed the Done ask")
        self.assertEqual(self.grants(governor), [],
                         "a wrong-hash DONE minted a grant")
        refused = self.refused(report, "8005")
        self.assertTrue(refused, report.owner)
        self.assertEqual(refused[0].get("code"), "request_invalid",
                         refused[0])

    def test_a_done_with_the_asked_hash_still_answers(self):
        governor = self.build()
        self.open_ask(governor, record_hash="d" * 64)
        self.comment(governor, "DONE %s %s" % (TICKET, "d" * 64), "8006")
        report = self.tick(governor)
        self.assertNotIn("ask:q-1", self.ask_ids(governor),
                         report.owner)
        self.assertTrue(self.grants(governor), report.owner)


if __name__ == "__main__":
    unittest.main()
