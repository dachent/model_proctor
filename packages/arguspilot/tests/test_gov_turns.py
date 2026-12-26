#!/usr/bin/env python3
"""GOV-2/GOV-3 through the record (WIRE-E 5): one wake per question turn.

A turn that ends on a question is woken once, with the lane's standing answer;
past GOV-3's limit the lane is held and paged once, and no further wake is
recorded. The wake is derived from the `turn_check` record — the sweep looks for
question events that have neither a wake reason with their own id nor a hold —
so a kill between the record and the wake loses nothing, and a turn is never
taken twice (the run that gave wakes `[1, 3, 3, 4]` took one turn's effect
twice).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_turns.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import reasons as reasons_module  # noqa: E402
import turns as turns_module  # noqa: E402

LANE = "s7a/lane-a"
TICKET = gov_kit.adapter_doubles.TICKET
QUESTION = "Which setting did you mean?"


class Base(GovCase):
    def started(self, governor, lane=LANE):
        report = self.tick(governor)
        for one in report.dispatch.get("started") or ():
            if one.get("lane") == lane:
                return governor, one["session_id"]
        raise AssertionError("the lane did not start: %s" % (report.dispatch,))

    def question_turn(self, governor, sid, text=QUESTION):
        """One turn of the lane that ends on a question."""
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-%s" % (len(one.get("turns") or ())),
                     {"content": [{"type": "text", "text": text}]})
        fake.finish(sid, "completed")
        return self.tick(governor)

    def clean_turn(self, governor, sid):
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-clean-%s" % (len(one.get("turns") or ())),
                     {"content": [{"type": "text", "text": "done, going on"}]})
        fake.finish(sid, "completed")
        return self.tick(governor)

    def wake_reasons(self, lane=LANE):
        """The lane's question wakes, read from its own entity's rows."""
        out = []
        for row in gov_kit.events(self.conn, "wake_reason"):
            if str(row["entity_id"]) != lane:
                continue
            body = json.loads(row["payload"])
            if str(body.get("reason_id") or "").startswith("question:"):
                out.append(body)
        return out

    def streaks(self, lane=LANE):
        return [one["streak"] for one in turns_module.questions(self.conn)
                if one["lane"] == lane]

    def wake_ids(self, lane=LANE):
        """The question turns this lane was woken for, each once."""
        ids = []
        for row in gov_kit.events(self.conn, "wake_reason"):
            if str(row["entity_id"]) != lane:
                continue
            body = json.loads(row["payload"])
            reason = str(body.get("reason_id") or "")
            # one wake per ended turn: the standing answer for a question, the
            # go-on for any other; a hold and a release are not wakes
            if body.get("kind") == "turn_ended"                 and (reason.startswith("question:")                         or reason.startswith("turn:"))                 and reason not in ids:
                ids.append(reason)
        return ids


class Quiet(Base):
    """The wake is only a record: the dispatch's own gates decide the prompt."""

    def _ticket(self, governor, state):
        """The ticket's state where the dispatch's W6 gate reads it (the tracker)."""
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, state, 0)

    def _turns_of(self, governor, sid):
        real = governor.host.turns
        try:
            return list(real(sid) or ())
        finally:
            pass

    def test_a_done_ticket_is_never_prompted_after_its_last_turn(self):
        governor, sid = self.started(self.governor())
        self._ticket(governor, "DONE")
        for _ in range(3):
            self.question_turn(governor, sid)
        for _ in range(2):
            self.tick(governor)
        prompts = (governor.host.fake.sessions[sid].get("turns") or ())
        asked = [one for one in prompts
                 if any("Decide inside your order" in str(item.get("text"))
                        for item in one.get("items") or ())]
        self.assertEqual(asked, [],
                         "a lane whose ticket is DONE was prompted: %s"
                         % ([one.get("prompt_id") for one in asked],))

    def test_a_blocked_ticket_is_never_prompted_after_its_last_turn(self):
        governor, sid = self.started(self.governor())
        self._ticket(governor, "BLOCKED")
        for _ in range(3):
            self.question_turn(governor, sid)
        for _ in range(2):
            self.tick(governor)
        prompts = (governor.host.fake.sessions[sid].get("turns") or ())
        asked = [one for one in prompts
                 if any("Decide inside your order" in str(item.get("text"))
                        for item in one.get("items") or ())]
        self.assertEqual(asked, [],
                         "a lane whose ticket is BLOCKED was prompted: %s"
                         % ([one.get("prompt_id") for one in asked],))

    def test_an_incident_blocks_the_wake_and_its_close_lets_it_through_once(self):
        """STO-4/R11: the lane stays blocked while the incident is open."""
        import incidents_store
        governor, sid = self.started(self.governor())
        with governor.store().unit(self.conn):
            incidents_store.open_incident(self.conn, "I-quiet", LANE,
                                          "a file", ["a rule"])
        first = self.question_turn(governor, sid)
        refused = [one for one in first.dispatch.get("refused") or ()
                   if one.get("code") == "lane_blocked"]
        self.assertTrue(refused, "the wake was not refused: %s"
                        % (first.dispatch.get("refused"),))
        self.assertFalse([one for one in first.dispatch.get("woken") or ()
                          if str(one.get("reason_id") or "")
                          .startswith("question:")],
                         "the answer went out behind an open incident")
        with governor.store().unit(self.conn):
            self.conn.execute(
                "UPDATE incidents SET status='closed', closed_at=?, "
                "close_record=?, close_source_id=? WHERE id='I-quiet'",
                (governor.now(), "closed by the owner", "owner:comment:1"))
        after = self.tick(governor)
        woken = [one for one in after.dispatch.get("woken") or ()
                 if str(one.get("reason_id") or "").startswith("question:")]
        self.assertEqual(len(woken), 1,
                         "the queued answer did not go out once after the "
                         "close: %s" % (after.dispatch.get("woken"),))
        third = self.tick(governor)
        again = [one for one in third.dispatch.get("woken") or ()
                 if str(one.get("reason_id") or "").startswith("question:")]
        self.assertEqual(again, [],
                         "the same answer went out twice: %s" % (again,))

    def test_an_incident_blocks_a_start_and_its_close_lets_it_through(self):
        import incidents_store
        governor = self.governor()
        with governor.store().unit(self.conn):
            incidents_store.open_incident(self.conn, "I-start", LANE,
                                          "a file", ["a rule"])
        report = self.tick(governor)
        self.assertEqual(report.dispatch.get("started"), [],
                         "a lane started behind an open incident: %s"
                         % (report.dispatch,))
        self.assertTrue([one for one in report.dispatch.get("refused") or ()
                         if one.get("code") == "lane_blocked"],
                        report.dispatch.get("refused"))
        with governor.store().unit(self.conn):
            self.conn.execute(
                "UPDATE incidents SET status='closed', closed_at=?, "
                "close_record=?, close_source_id=? WHERE id='I-start'",
                (governor.now(), "closed by the owner", "owner:comment:1"))
        after = self.tick(governor)
        self.assertTrue(after.dispatch.get("started"),
                        "the lane did not start once the incident closed: %s"
                        % (after.dispatch,))

    def test_another_lane_is_not_blocked_by_the_incident(self):
        import incidents_store
        governor = self.governor()
        other = dict(gov_kit.TARGET)
        other.update(key="t-2", lane="s7a/lane-b", tracker_ticket="PROJ-2",
                     selection={"keys": ["PROJ-2"]})
        governor._raw_tracker.tickets["PROJ-2"] = ifc.TicketView(
            "PROJ-2", "In Progress", 0)
        body = self.roots.config(targets=list(governor.targets) + [other])
        import tick as tick_module
        governor.close()
        governor = tick_module.Governor(body)
        self.addCleanup(governor.close)
        with governor.store().unit(self.conn):
            incidents_store.open_incident(self.conn, "I-one", LANE,
                                          "a file", ["a rule"])
        report = self.tick(governor)
        mine = [one for one in report.dispatch.get("refused") or ()
                if one.get("code") == "lane_blocked"]
        self.assertEqual([one.get("lane") for one in mine], [LANE],
                         "the incident blocked more than its lane: %s"
                         % (report.dispatch.get("refused"),))

    def test_an_unreadable_incident_store_blocks_and_names_it(self):
        import outbound_gate
        governor, sid = self.started(self.governor())
        real = outbound_gate.store.open_incidents

        def cannot_read(conn, lane=None):
            raise ifc.InterfaceRefused("Incidents", "open_incidents",
                                       ifc.SCHEMA_REFUSED, "the store is not there")

        outbound_gate.store.open_incidents = cannot_read
        try:
            report = self.tick(governor)
        finally:
            outbound_gate.store.open_incidents = real
        refused = [one for one in report.dispatch.get("refused") or ()
                   if one.get("code") == "lane_blocked"]
        self.assertTrue(refused, "an unreadable store did not block: %s"
                        % (report.dispatch,))
        self.assertIn("not there", json.dumps(refused), refused)


class TheLimit(Base):
    def test_one_and_two_are_woken_and_three_is_held_and_paged_once(self):
        governor, sid = self.started(self.governor())
        first = self.question_turn(governor, sid)
        second = self.question_turn(governor, sid)
        third = self.question_turn(governor, sid)
        fourth = self.question_turn(governor, sid)
        reasons = self.wake_reasons()
        self.assertEqual(len(self.wake_ids()), 2,
                         "the trail woken %d times: %s"
                         % (len(self.wake_ids()), reasons))
        self.assertEqual(self.streaks(), [1, 2, 3, 4],
                         "the streak is not the lane's consecutive questions")
        pages = [one for one in third.pages
                 if one.get("code") == "turn_question_limit"]
        self.assertTrue(pages, "the limit paged nothing: %s" % (third.pages,))
        self.assertFalse([one for one in fourth.pages
                          if one.get("state") == "delivered"],
                         "the fourth turn paged again: %s" % (fourth.pages,))
        comments = [one for one in governor._raw_tracker.comments.get(
            gov_kit.adapter_doubles.TICKET, ())
            if "turns in a row on a question" in str(one.body)]
        self.assertEqual(len(comments), 1,
                         "the limit was paged %d times" % len(comments))
        self.assertTrue(reasons_module.held(self.conn, LANE),
                        "the lane past the limit is not held")

    def test_a_clean_turn_resets_the_count(self):
        governor, sid = self.started(self.governor())
        self.question_turn(governor, sid)
        self.question_turn(governor, sid)
        self.clean_turn(governor, sid)
        self.question_turn(governor, sid)
        self.assertEqual(self.streaks(), [1, 2, 1],
                         "a clean turn did not reset the count")
        # one wake per ended turn: two questions, the clean turn (go on), the
        # question after it
        self.assertEqual(len(self.wake_ids()), 4,
                         "a turn was woken twice or not at all: %s"
                         % (self.wake_ids(),))
        go_on = [one for one in self.wake_ids() if one.startswith("turn:")]
        self.assertEqual(len(go_on), 1, "the clean turn got no single go-on: %s"
                         % (self.wake_ids(),))

    def test_the_owner_s_release_starts_a_new_count(self):
        governor, sid = self.started(self.governor())
        for _ in range(3):
            self.question_turn(governor, sid)
        self.assertTrue(reasons_module.held(self.conn, LANE))
        reasons_module.release(governor.store(), self.conn, LANE,
                               "the owner answered")
        fourth = self.question_turn(governor, sid)
        self.assertFalse(reasons_module.held(self.conn, LANE),
                         "the released lane is still held")
        self.assertEqual(self.streaks(), [1, 2, 3, 1],
                         "the release did not start a new count")
        self.assertEqual(len(self.wake_ids()), 3,
                         "the turn after the release was not woken: %s"
                         % (fourth.turns,))

    def test_a_kill_between_the_record_and_the_wake_loses_nothing(self):
        governor, sid = self.started(self.governor())
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-kill",
                     {"content": [{"type": "text", "text": QUESTION}]})
        fake.finish(sid, "completed")
        # the scan runs and the governor dies before the wake: the record stands
        report = governor.run_tick.__self__  # noqa: F841 - the tick is not used
        lane_view = {"lanes": {LANE: {"session_id": sid}}}
        turns_module.scan(governor, type("R", (), {"dispatch": lane_view})())
        self.assertEqual(self.wake_ids(), [],
                         "the fixture woke the turn before the kill")
        self.assertEqual(len(turns_module.questions(self.conn)), 1,
                         "the record was not written")
        self.tick(governor)
        self.assertEqual(len(self.wake_ids()), 1,
                         "a record whose wake was lost was not sent once")
        self.tick(governor)
        self.assertEqual(len(self.wake_ids()), 1,
                         "the recovered wake was sent twice")

    def test_a_turn_with_no_readable_text_is_told_to_go_on_once(self):
        governor, sid = self.started(self.governor())
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        # the host answers a turn whose items carry no text: the scan cannot read
        # it, so the record says so and the lane is told to go on once
        real = governor.host.turns

        def no_text(session, *args, **kwargs):
            turns = list(real(session, *args, **kwargs))
            return [dict(turns[-1], items=[])] if turns else turns

        governor.host.turns = no_text
        try:
            report = self.tick(governor)
        finally:
            governor.host.turns = real
        import json
        records = [json.loads(row["payload"]) for row in
                   gov_kit.events(self.conn, "turn_check")]
        mine = [row for row in records if row.get("turn_id")][-1]
        self.assertEqual((mine.get("effect") or {}).get("kind"), "unreadable",
                         mine)
        go_on = [one for one in self.wake_ids() if one.startswith("turn:")]
        self.assertEqual(len(go_on), 1,
                         "an unreadable turn was not told to go on once: %s"
                         % (self.wake_ids(),))
        self.assertTrue((report.turns.get("woken") or {}).get("unreadable"),
                        "the unreadable turn was not named: %s"
                        % (report.turns,))

    def test_ten_lanes_are_counted_apart(self):
        targets = []
        for number in range(10):
            body = dict(gov_kit.TARGET)
            body.update(key="t-%d" % number, lane="s7a/lane-%d" % number,
                        tracker_ticket=gov_kit.adapter_doubles.TICKET,
                        selection={"keys": [gov_kit.adapter_doubles.TICKET]})
            targets.append(body)
        governor = self.governor(targets=targets)
        report = self.tick(governor)
        sids = {one["lane"]: one["session_id"]
                for one in report.dispatch.get("started") or ()}
        self.assertGreaterEqual(len(sids), 3, report.dispatch)
        for lane, sid in list(sids.items()):
            for _ in range(2):
                fake = governor.host.fake
                one = fake.sessions[sid]
                fake.finish(sid, "completed")
                fake._prompt(one, "p-%s" % (len(one.get("turns") or ())),
                             {"content": [{"type": "text",
                                           "text": QUESTION}]})
                fake.finish(sid, "completed")
                self.tick(governor)
        streaks = {}
        for one in turns_module.questions(self.conn):
            streaks.setdefault(one["lane"], []).append(one["streak"])
        self.assertEqual(len(streaks), len(sids),
                         "the lanes were not counted apart: %s" % (streaks,))
        for lane, values in streaks.items():
            self.assertEqual(values, [1, 2],
                             "%s was counted with another lane's turns: %s"
                             % (lane, streaks))


if __name__ == "__main__":
    unittest.main()
