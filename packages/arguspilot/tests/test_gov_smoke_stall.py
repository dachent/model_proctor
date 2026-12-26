#!/usr/bin/env python3
"""S7b-2's small twin of the smoke: the floor's reading, the stall's pages, the
heartbeat's rule and the provider retry, in one process and a few seconds.

The smoke itself runs the governor as the release definition's own process
(`tests/smoke/smoke_s7b2.py`) and is not part of this suite; these are the same
decisions at the seam the smoke cannot reach in under 20 seconds.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import sys
import time
import unittest

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG / "gov"))

import deadman  # noqa: E402
import gov_kit  # noqa: E402
import retry  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
LANE = "s7a/lane-a"


def _target(key, lane, ticket):
    body = dict(gov_kit.TARGET)
    body.update(key=key, lane=lane, tracker_ticket=ticket, repo="example/" + key)
    return body


def _comments(tracker, ticket=TICKET):
    return [{"id": one.comment_id, "body": one.body, "key": one.key,
             "at": one.at} for one in tracker.comments.get(ticket, ())]


class Comment:
    def __init__(self, one):
        self.comment_id = one["id"]
        self.body = one["body"]
        self.at = one["at"]


class Reading(gov_kit.GovCase):
    """The floor's numbers: in flight counted, a freed slot taken again at once."""

    def test_the_reading_names_the_running_lanes(self):
        targets = [_target("t-%d" % n, "s7b/r%d" % n, TICKET) for n in (1, 2)]
        governor = self.governor(targets=targets,
                                 cap=dict(gov_kit.CAP, provider_max_in_flight=2))
        report = self.tick(governor)
        self.assertEqual(len(report.dispatch["started"]), 2, report.dispatch)
        second = self.tick(governor)
        # N1: a lane started inside the meter's window is counted by the meter,
        # not a second time by the reading; the reading names it instead
        row = self.conn.execute(
            "SELECT provider_in_flight, provider_source, incomplete "
            "FROM cap_readings ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertEqual(row["provider_in_flight"], 0,
                         "a young slot was counted by the reading as well")
        self.assertIn("young slot(s) counted by the meter", row["provider_source"])
        self.assertEqual(row["incomplete"], 0)
        decision = self.conn.execute(
            "SELECT terms FROM cap_decisions ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        terms = json.loads(decision["terms"])
        self.assertEqual(terms["slots"]["settle_seconds"], 300,
                         "the tick overrode the meter's ruling window")
        # past the window the reading counts them, and names them busy
        from datetime import datetime, timedelta
        moment = datetime.strptime(governor.now(), "%Y-%m-%dT%H:%M:%SZ") + \
            timedelta(seconds=301)
        governor._clock.set(moment.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.tick(governor)
        after = self.conn.execute(
            "SELECT provider_in_flight, provider_source FROM cap_readings "
            "ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertEqual(after["provider_in_flight"], 2,
                         "two old busy lanes are not in the reading: %s"
                         % (after["provider_source"],))

    def test_a_freed_slot_is_taken_in_the_same_tick(self):
        targets = [_target("t-%d" % n, "s7b/r%d" % n,
                           {1: TICKET}.get(n, "PROJ-2")) for n in (1, 2, 3)]
        governor = self.governor(targets=targets,
                                 cap=dict(gov_kit.CAP, provider_max_in_flight=2))
        self.tick(governor)
        # the stores' time has whole seconds: two ticks inside one second are
        # one instant to the meter, and the smoke's ticks are 30 s apart
        time.sleep(1.1)
        first = [one for one in governor.host.fake.sessions]
        self.assertEqual(len(first), 2)
        # the first lane's turn ends and its ticket goes quiet: the slot is free
        governor.host.fake.finish(first[0])
        # the finished lane's ticket goes quiet (the owner's Done, doubled)
        import interfaces as ifc
        governor._raw_tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "DONE", 1)
        report = self.tick(governor)
        lanes = [one.get("lane") for one in report.dispatch["started"]]
        self.assertIn("s7b/r3", lanes,
                      "the freed slot was not taken in the next tick: %s"
                      % (report.dispatch,))


class Stall(gov_kit.GovCase):
    """A still lane pages once; a moving one does not."""

    def test_a_still_lane_pages_once_and_a_moving_one_not(self):
        governor = self.governor()
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        governor.host.fake.sessions[sid]["updated_at"] = int(
            (time.time() - 900) * 1000)
        self.tick(governor)
        pages = self._pages(governor, "missed_progress")
        self.assertEqual(len(pages), 1, pages)
        self.tick(governor)
        self.assertEqual(len(self._pages(governor, "missed_progress")), 1,
                         "the same stall was paged twice")
        governor.host.fake.sessions[sid]["updated_at"] = int(time.time() * 1000)
        self.tick(governor)
        self.assertEqual(len(self._pages(governor, "missed_progress")), 1,
                         "a lane that moved was paged")

    def _pages(self, governor, code):
        return [one for one in _comments(governor._raw_tracker)
                if code in str(one["body"]) or code in str(one["key"])]


class Provider(gov_kit.GovCase):
    """A passing failure resumes once in the session; a permanent one is held."""

    def test_the_passing_failure_is_resumed_once_in_the_session(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        governor.host.fake.finish(sid, "completed",
                                  error={"status_code": 429, "code": "rate_limited",
                                         "message": "too many requests"})
        report = self.tick(governor)
        woken = report.dispatch["woken"]
        self.assertTrue(woken, report.dispatch)
        self.assertEqual(woken[0]["session_id"], sid,
                         "the retry ran in another session")
        self.assertEqual(woken[0]["reason"], "provider_error")
        self.tick(governor)
        prompts = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='prompt' AND "
            "entity_id=?", (LANE,)).fetchone()[0]
        self.tick(governor)
        again = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='prompt' AND "
            "entity_id=?", (LANE,)).fetchone()[0]
        self.assertEqual(prompts, again, "the failure was retried twice")

    def test_a_permanent_failure_is_held_and_reported(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        governor.host.fake.finish(sid, "completed",
                                  error={"status_code": 401, "code": "unauthorized",
                                         "message": "the provider refused it"})
        report = self.tick(governor)
        held = [one for one in report.dispatch["no_start"]
                if one.get("state") == "held"]
        self.assertTrue(held, report.dispatch)
        self.assertEqual(held[0]["code"], "policy_refused")
        before = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='prompt'"
        ).fetchone()[0]
        self.tick(governor)
        after = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='prompt'"
        ).fetchone()[0]
        self.assertEqual(before, after, "a held lane was retried")

    def test_the_wait_grows_and_the_limit_is_one_retry(self):
        self.assertEqual(retry.wait_for(1, 30), 30)
        self.assertEqual(retry.wait_for(2, 30), 60)
        first = retry.plan({"status": 429}, 0, base=30)
        self.assertTrue(first["retry"])
        self.assertEqual(first["wait_s"], 30)
        second = retry.plan({"status": 429}, 1, base=30)
        self.assertFalse(second["retry"])
        self.assertEqual(second["reason"], "one retry only")
        self.assertEqual(retry.classify({"status": 401}), "permanent")
        self.assertEqual(retry.failure_of({"status": "ended", "error": {
            "status_code": 503, "message": "unavailable"}}),
                         {"status": 503, "reason": None, "text": "unavailable"})


class Heartbeat(gov_kit.GovCase):
    """The beat on the tracker, at most once per window, and the rule on it."""

    def test_the_beat_is_written_once_and_the_rule_pages_once(self):
        path = self.roots.tmp / "tracker.json"
        governor = self.governor(fake_tracker=str(path),
                                 heartbeat_ticket="PROJ-2")
        report = self.tick(governor)
        self.assertEqual((report.heartbeat or {}).get("state"), "written",
                         report.heartbeat)
        self.tick(governor)
        beats = [one for one in _comments(governor._raw_tracker, "PROJ-2")
                 if str(one["body"]).startswith(deadman.HEARTBEAT_MARK)]
        self.assertEqual(len(beats), 1, "the beat was written twice in a window")
        beat = deadman.last_beat_epoch([Comment(one) for one in beats])
        self.assertIsNotNone(beat)
        rule = deadman.rule_definition(heartbeat_ticket="PROJ-2",
                                       page_ticket=TICKET)
        sent = []

        def deliver(payload):
            sent.append(payload)
            return {"comment_id": "c-%d" % len(sent)}

        def read_back(comment_id):
            return {"id": comment_id}

        comments = [Comment(one) for one in beats]
        healthy = deadman.run_rule(rule, at=beat + 60, comments=comments,
                                   deliver=deliver, read_back=read_back)
        self.assertIsNone(healthy["decision"]["page"])
        stale = deadman.run_rule(rule, at=beat + deadman.STALE_AFTER_S + 1,
                                 comments=comments, deliver=deliver,
                                 read_back=read_back, state=healthy["state"])
        self.assertEqual(stale["decision"]["page"], deadman.PAGE_STALE)
        self.assertEqual(stale["page"]["delivery"], "read_back")
        repeat = deadman.run_rule(rule, at=beat + 2000, comments=comments,
                                  deliver=deliver, read_back=read_back,
                                  state=stale["state"])
        self.assertIn("skipped", repeat["page"])
        # the rule's state lost (a restart): the tracker's own key still answers
        cold = deadman.run_rule(rule, at=beat + 2100, comments=comments,
                                deliver=deliver, read_back=read_back,
                                known=lambda key: {"remote_id": "c-1"})
        self.assertIn("skipped", cold["page"])
        self.assertEqual(len(sent), 1, "the rule paged twice for one condition")

    def test_an_unreadable_beat_pages_unknown(self):
        rule = deadman.rule_definition(heartbeat_ticket="PROJ-2",
                                       page_ticket=TICKET)
        sent = []
        answer = deadman.run_rule(
            rule, at=1000.0, comments=[], deliver=lambda one: (
                sent.append(one) or {"comment_id": "c-1"}))
        self.assertEqual(answer["decision"]["page"], deadman.PAGE_UNKNOWN)
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
