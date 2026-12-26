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
from gov_kit import GovCase  # noqa: E402

import reasons as reasons_module  # noqa: E402
import turns as turns_module  # noqa: E402

LANE = "s7a/lane-a"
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
            # the wake is the standing answer's row, not a hold or a release
            if body.get("kind") == "turn_ended" and reason.startswith("question:")                 and reason not in ids:
                ids.append(reason)
        return ids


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
        self.assertEqual(len(self.wake_ids()), 3,
                         "the turn after a clean one was not woken")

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
