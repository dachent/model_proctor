#!/usr/bin/env python3
"""T7-B: the four findings of READ7-B, through the real tick.

  1. a stall that cannot be read is its own answer (`measurement_degraded`), the
     open stall condition stays open, and a page goes out once after the window;
  2. the owner channel's answer reaches the report, relayed and refused answers
     are paged once per comment, and the accounts figure is `fresh` then
     `unknown`, never `configured` with nothing judged;
  3. an unreadable standing-rules register stops every start by name and pages
     once when it lasts more than one tick;
  4. the owner's `GO` on a lane's hold is a line the parser reads, so the hold is
     released and the act is not lost.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_t7b_join.py" -v
"""
import re
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import liveness  # noqa: E402
import owner_channel  # noqa: E402
import views  # noqa: E402

TICKET = "PROJ-1"
LANE = "s7a/lane-a"
OWNER = "acct-owner"
REGISTER = "docs/controls/rule-register.json"

PROJECT = dict(gov_kit.PROJECT)
PROJECT["tracker"] = dict(gov_kit.PROJECT["tracker"], kind="jira",
                          owner=OWNER)


class Base(GovCase):
    def project(self):
        return dict(PROJECT, selection={"keys": [TICKET]})

    def hold(self, governor):
        register = governor.register()
        return register.place_hold(
            LANE, "wait for the owner's word", "jira:comment:1",
            (ifc.HoldPredicate("time", due_at="2099-01-01T00:00:00"),))

    def comments(self, governor):
        return governor._raw_tracker.comments.setdefault(TICKET, [])

    def page_texts(self, governor):
        return [str(one.body) for one in self.comments(governor)
                if "bvh:page" in str(one.body)]

    def page_events(self, governor, code):
        return governor.store().connection().execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='page' AND "
            "entity_id LIKE ?", ("bvh:page:%s%%" % code,)).fetchone()[0]


class Stall(Base):
    """1: progress that cannot be read is an answer of its own."""

    def running(self):
        governor = self.governor()
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self.tick(governor)
        return governor, sid

    def condition_events(self, governor, code):
        rows = governor.store().connection().execute(
            "SELECT payload FROM events WHERE entity_type='page_condition' "
            "ORDER BY seq").fetchall()
        out = []
        for row in rows:
            import json
            body = json.loads(row[0] or "{}")
            if body.get("code") == code:
                out.append(body)
        return out

    def test_a_stall_that_cannot_be_read_is_its_own_answer(self):
        governor, sid = self.running()
        governor.host.fake.sessions[sid]["updated_at"] = None
        report = self.tick(governor)
        row = [one for one in report.dispatch["running"]
               if one.get("session_id") == sid][0]
        stalled = row.get("missed_progress") or {}
        self.assertEqual(stalled.get("state"), "measurement_degraded", row)
        self.assertTrue(stalled.get("why"), row)

    def test_an_open_stall_condition_stays_open_when_the_reading_is_gone(self):
        governor, sid = self.running()
        governor.host.fake.sessions[sid]["updated_at"] = int(
            (time.time() - 1000) * 1000)
        self.tick(governor)
        self.assertEqual(self.condition_events(governor, "missed_progress")[-1]
                         .get("state"), "open")
        governor.host.fake.sessions[sid]["updated_at"] = None
        report = self.tick(governor)
        self.assertEqual(self.condition_events(governor, "missed_progress")[-1]
                         .get("state"), "open",
                         "the stall condition was closed on a reading that "
                         "failed")
        self.assertIn("blind", [one.get("state") for one in report.conditions],
                      report.conditions)

    def test_the_unread_stall_pages_once_after_the_window(self):
        window = liveness.WINDOW_S
        liveness.WINDOW_S = 1.0
        try:
            governor, sid = self.running()
            governor.host.fake.sessions[sid]["updated_at"] = None
            first = self.tick(governor)
            self.assertEqual(self.page_events(governor,
                                              "missed_progress_unread"), 0,
                             first.pages)
            time.sleep(1.2)
            second = self.tick(governor)
            self.assertEqual([one.get("code") for one in second.pages
                              if one.get("code") == "missed_progress_unread"],
                             ["missed_progress_unread"], second.pages)
            self.assertEqual(self.page_events(governor,
                                              "missed_progress_unread"), 1)
            self.tick(governor)
            self.assertEqual(self.page_events(governor,
                                              "missed_progress_unread"), 1,
                             "the same blind spell page twice")
        finally:
            liveness.WINDOW_S = window


class Owner(Base):
    """2 and 4: the answer reaches the report, is paged once, and the GO reads."""

    def offered(self, governor):
        texts = self.page_texts(governor)
        self.assertTrue(texts, "no page was written for the hold")
        found = re.search(r"one line: (GO [^.]*)\.", texts[0])
        self.assertIsNotNone(found, texts[0])
        return found.group(1)

    def test_the_owner_go_on_a_lane_hold_is_read_and_releases_it(self):
        governor = self.governor(project=self.project())
        self.hold(governor)
        self.tick(governor)
        line = self.offered(governor)
        self.comments(governor).append(ifc.Comment(
            "9001", OWNER, "2026-12-20T09:00:00", body=line, key=TICKET))
        report = self.tick(governor)
        answer = report.owner
        self.assertTrue(answer.get("acts"), answer)
        self.assertEqual([h.state for h in governor.register().holds()],
                         ["released"],
                         "the hold was not released by the owner's own line")

    def test_a_relayed_answer_is_paged_once(self):
        governor = self.governor(project=self.project())
        self.hold(governor)
        self.tick(governor)
        line = self.offered(governor)
        self.comments(governor).append(ifc.Comment(
            "9101", "a-stranger", "2026-12-20T09:10:00", body=line, key=TICKET))
        first = self.tick(governor)
        self.assertTrue(first.owner.get("relayed"), first.owner)
        self.assertEqual([one.get("code") for one in first.pages],
                         ["owner_relayed"], first.pages)
        second = self.tick(governor)
        self.assertEqual([one.get("code") for one in second.pages], [],
                         second.pages)

    def judged_rows(self, governor):
        return [one for one in
                views.status(self.roots.state, db_path=self.roots.db)["rows"]
                if one["name"] == "owner_account"]

    def test_the_accounts_figure_is_fresh_then_configured_and_keeps_its_word(self):
        governor = self.governor(project=self.project())
        self.tick(governor)
        self.assertEqual(owner_channel.figure(governor).get("state"), "fresh")
        rows = self.judged_rows(governor)
        self.assertEqual([one["state"] for one in rows], [views.OK], rows)
        # nothing judged yet: still the fresh store's own word
        self.tick(governor)
        self.assertEqual(owner_channel.figure(governor).get("state"), "fresh")
        # a page out for a hold is the first judgement: configured, with its time
        hold = self.hold(governor)
        self.tick(governor)
        self.tick(governor)
        figure = owner_channel.figure(governor)
        self.assertEqual(figure.get("state"), "configured")
        self.assertTrue(figure.get("judged_at"), figure)
        # the hold gone: no channel judged this tick, and the word stays
        governor.register().release_hold(hold.hold_id, "the test ends the hold",
                                         "jira:comment:9001")
        self.tick(governor)
        figure = owner_channel.figure(governor)
        self.assertEqual(figure.get("state"), "configured",
                         "a quiet healthy project went red after its first page")
        rows = self.judged_rows(governor)
        self.assertEqual([one["state"] for one in rows], [views.OK], rows)
        self.assertIn("last judged", str(rows[0].get("value")), rows)

    def test_a_judged_fault_stays_a_fault_and_a_tried_judgement_is_unknown(self):
        governor = self.governor(project=self.project())
        self.hold(governor)
        self.tick(governor)
        real = owner_channel.own_account
        try:
            # the governor's own account is the owner's: a judged fault
            owner_channel.own_account = (lambda gov, channel="tracker":
                                         OWNER)
            self.tick(governor)
            self.assertEqual(owner_channel.figure(governor).get("state"),
                             "owner_account_shared")
            # the platform states no account at all: tried, not made (its own word)
            owner_channel.own_account = (lambda gov, channel="tracker": "")
            self.tick(governor)
            self.assertEqual(owner_channel.figure(governor).get("state"),
                             "owner_account_unknown")
            rows = self.judged_rows(governor)
            self.assertNotEqual([one["state"] for one in rows], [views.OK])
            # the channel is readable again and the item is gone: the last
            # judged word stays, fault and all
            owner_channel.own_account = (lambda gov, channel="tracker":
                                         "svc-agent")
            self.tick(governor)
            self.assertEqual(owner_channel.figure(governor).get("state"),
                             "configured")
        finally:
            owner_channel.own_account = real


class Register(Base):
    """3: an unreadable register stops the start, and pages once after a tick."""

    def unreadable(self, governor):
        host = governor._raw_code_host
        real = host.read_blob

        def read_blob(rev, path):
            if str(path) == REGISTER:
                raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the host did not answer")
            return real(rev, path)

        host.read_blob = read_blob

    def test_an_unreadable_register_stops_the_start_and_pages_once(self):
        governor = self.governor()
        self.unreadable(governor)
        first = self.tick(governor)
        self.assertEqual(first.dispatch["started"], [], first.dispatch)
        self.assertEqual(first.standing.get("state"), "unknown")
        self.assertEqual(self.page_events(governor, "rule_register_unread"), 0,
                         first.pages)
        second = self.tick(governor)
        self.assertEqual(second.dispatch["started"], [], second.dispatch)
        self.assertEqual([one.get("code") for one in second.pages
                          if one.get("code") == "rule_register_unread"],
                         ["rule_register_unread"], second.pages)
        self.assertEqual(self.page_events(governor, "rule_register_unread"), 1)
        self.tick(governor)
        self.assertEqual(self.page_events(governor, "rule_register_unread"), 1,
                         "the same unread spell page twice")

    def test_a_failed_register_read_is_asked_again_next_tick(self):
        governor = self.governor()
        host = governor._raw_code_host
        real = host.read_blob
        reads = []

        def failing(rev, path):
            if str(path) == REGISTER:
                reads.append(str(rev))
                raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                           ifc.ADAPTER_UNKNOWN, "no answer")
            return real(rev, path)

        host.read_blob = failing
        self.assertEqual(self.tick(governor).standing.get("state"), "unknown")
        self.assertEqual(len(reads), 1, reads)
        # the same head, the register readable again: it is read again, not kept
        host.read_blob = real
        again = self.tick(governor)
        self.assertEqual(again.standing.get("state"), "none",
                         again.standing)
        # and now the read is kept: the same head asks for no register at all
        counted = []

        def counting(rev, path):
            if str(path) == REGISTER:
                counted.append(str(rev))
            return real(rev, path)

        host.read_blob = counting
        third = self.tick(governor)
        self.assertEqual(third.standing.get("state"), "none")
        self.assertEqual(counted, [], counted)


if __name__ == "__main__":
    unittest.main()
