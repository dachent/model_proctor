#!/usr/bin/env python3
"""The owner's recorded answer closes an incident; nobody else's does.

STO-4/AUT-8: an incident keeps its lane blocked until the owner closes it, and
the owner's word is one exact line in the tracker where the page was written:
`CLOSE <incident id>`. The governor reads it each tick, compares the comment's
author with the project's `code.owner`, binds the line to the incident it names,
uses one comment once, and closes through `core/incidents.py`'s own close. A lane
or an agent cannot close one, and an answer to another incident is not this one's.

Every case runs through real ticks of the shipped governor: the incident is
opened by the store's own function, the page is posted by the tick, the answer is
a comment on the page ticket, and the lane's start is the dispatch's own answer.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_ops_b_incidents.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import incidents_store  # noqa: E402

LANE = "s7a/lane-a"
TICKET = gov_kit.adapter_doubles.TICKET
OWNER = "acct-owner"
STRANGER = "acct-stranger"
AGENT = "acct-agent"
INCIDENT = "INC-20261226T000000-aaaa1111"
OTHER = "INC-20261226T000000-bbbb2222"
OTHER_LANE = "s7a/lane-b"
OTHER_TARGET = "PROJ-2"


class OwnerAnswer(GovCase):
    """One governor, kept across ticks, so its tracker holds the answers."""

    def _project(self):
        """A jira-shaped project whose tracker names the owner's account id."""
        body = dict(gov_kit.PROJECT)
        body["code"] = dict(body["code"], owner=OWNER)
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=OWNER)
        return body

    def _governor(self):
        governor = self.governor(project=self._project())
        # the platform double states the account the governor writes as
        governor._raw_tracker.principal = "svc-agent"
        return governor

    def _open(self, incident=INCIDENT, lane=LANE, target=TICKET):
        """One incident through the store's own open, in its own transaction.

        The store never doubles an open incident on one (lane, target): a second
        incident needs a second lane and target, which is what `OTHER` names.
        """
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            incidents_store.open_incident(conn, incident, lane, target,
                                          ["synthetic_scan"],
                                          at="2026-12-26T00:00:00")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def _answer(self, governor, body, author=OWNER, comment_id=None):
        tracker = governor._raw_tracker
        tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(comment_id or ("c-" + author), author,
                        "2026-12-26T00:00:00", body=body, key=TICKET))

    def _open_count(self):
        return len(incidents_store.open_incidents(self.conn))

    def _started(self, report):
        return [one for one in report.dispatch.get("started") or ()
                if one.get("lane") == LANE]

    def test_1_an_open_incident_blocks_the_lane(self):
        governor = self._governor()
        self._open()
        report = self.tick(governor)
        refused = [one for one in report.dispatch.get("refused") or ()
                   if one.get("lane") == LANE]
        self.assertTrue(refused, report.dispatch)
        self.assertEqual(refused[0].get("code"), "lane_blocked", refused[0])
        self.assertEqual(self._started(report), [])

    def test_2_the_owners_answer_closes_it_and_the_lane_starts(self):
        governor = self._governor()
        self._open()
        self.tick(governor)
        self._answer(governor, "CLOSE " + INCIDENT)
        self.tick(governor)
        self.assertEqual(self._open_count(), 0)
        # the lane starts in the close tick itself or the one after it: both are
        # the dispatch's own answer, and the incident no longer blocks either
        after = self.tick(governor)
        running = [one for one in after.dispatch.get("running") or ()
                   if one.get("lane") == LANE]
        self.assertTrue(self._started(after) or running, after.dispatch)

    def test_3_a_strangers_answer_does_not_close_it(self):
        governor = self._governor()
        self._open()
        self.tick(governor)
        self._answer(governor, "CLOSE " + INCIDENT, author=STRANGER)
        self.tick(governor)
        self.assertEqual(self._open_count(), 1)

    def test_4_an_agents_answer_does_not_close_it(self):
        governor = self._governor()
        self._open()
        self.tick(governor)
        self._answer(governor, "CLOSE " + INCIDENT, author=AGENT)
        self.tick(governor)
        self.assertEqual(self._open_count(), 1)

    def test_5_an_answer_to_another_incident_closes_nothing(self):
        governor = self._governor()
        self._open(INCIDENT)
        self._open(OTHER, lane=OTHER_LANE, target=OTHER_TARGET)
        self.tick(governor)
        self._answer(governor, "CLOSE " + OTHER)
        self.tick(governor)
        self.assertEqual(self._open_count(), 1)
        open_ids = [row["id"] for row in incidents_store.open_incidents(
            self.conn)]
        self.assertEqual(open_ids, [INCIDENT])

    def test_6_one_answer_is_used_once(self):
        governor = self._governor()
        self._open(INCIDENT)
        self._open(OTHER, lane=OTHER_LANE, target=OTHER_TARGET)
        self.tick(governor)
        self._answer(governor, "CLOSE " + INCIDENT, comment_id="c-once")
        self.tick(governor)
        self.assertEqual(self._open_count(), 1)
        # the same comment read again: one line, one act, and it is spent
        self._answer(governor, "CLOSE " + INCIDENT, comment_id="c-once")
        again = self.tick(governor)
        self.assertEqual(self._open_count(), 1)
        acts = [one for one in again.owner.get("acts") or ()
                if one.get("source") == "comment:c-once"]
        self.assertEqual(acts, [], again.owner.get("acts"))
        # S4-O25 (J-6): the same comment id *edited* to name the other incident
        # is a new act, named as the edit -- never silently re-cursored
        self._answer(governor, "CLOSE " + OTHER, comment_id="c-once")
        edited = self.tick(governor)
        self.assertEqual(self._open_count(), 0)
        named = [one for one in edited.owner.get("edited") or ()
                 if one.get("comment_id") == "c-once"]
        self.assertEqual([one.get("code") for one in named],
                         ["owner_comment_edited"], edited.owner.get("edited"))

    def test_7_a_comment_that_is_not_only_the_act_is_no_answer(self):
        governor = self._governor()
        self._open()
        self.tick(governor)
        self._answer(governor, "please close " + INCIDENT + " when you can")
        self.tick(governor)
        self.assertEqual(self._open_count(), 1)


if __name__ == "__main__":
    unittest.main()
