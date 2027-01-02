#!/usr/bin/env python3
"""GOV-2 R23/R24 after the independent review (part E): what a child is, the
states the closers write, one resume per dependency, the spent watch, the
watch's deadline and lane, an unreadable deadline, and the question streak.

Every node runs the shipped tick (`Governor.tick()` through `gov_kit`) or the
shipped spool verb applied by it; the review's reproductions are the cases.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o12_repairs.py" -v
"""
import itertools
import json
import subprocess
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
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import ops  # noqa: E402
import state_service  # noqa: E402
from gov_kit import GovCase  # noqa: E402

LANE = "s7a/lane-a"
LANE_B = "s7a/lane-b"
TICKET = adapter_doubles.TICKET
OTHER_TICKET = "PROJ-2"
#: Ids a fixture makes come from a counter of the process, never from the clock:
#: GitHub's Windows clock is coarse, and two calls in one tick get one number.
_IDS = itertools.count(1)


class Base(GovCase):
    def start_lane(self, **over):
        governor = self.governor(**over)
        report = self.tick(governor)
        for one in report.dispatch.get("started") or ():
            if one.get("lane") == LANE:
                return governor, one["session_id"]
        raise AssertionError("the lane did not start: %s" % (report.dispatch,))

    def open_child(self, governor, parent_sid, sid="child-1", state="active",
                   lane=LANE):
        conn = governor.store().connection()
        conn.execute("INSERT INTO sessions(sid, name, lane, parent_sid, state) "
                     "VALUES(?, ?, ?, ?, ?)",
                     (sid, ">> " + lane, lane, parent_sid, state))
        conn.commit()

    def close_child(self, governor, sid, state="closed"):
        conn = governor.store().connection()
        conn.execute("UPDATE sessions SET state=? WHERE sid=?", (state, sid))
        conn.commit()

    def end_turn(self, governor, sid,
                 text="I passed it on; the child carries it."):
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-%d" % next(_IDS),
                     {"content": [{"type": "text", "text": text}]})
        fake.finish(sid, "completed")

    def last_effect(self, report, lane=LANE):
        found = [row for row in report.turns["turns"]
                 if row.get("lane") == lane and row.get("effect")]
        return found[-1] if found else None

    def reasons(self, lane=LANE):
        out = []
        for row in gov_kit.events(self.conn, "wake_reason"):
            if str(row["entity_id"]) != lane:
                continue
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict):
                out.append(body)
        return out

    def dependency_reasons(self, lane=LANE):
        """The dependency resumes recorded for the lane (the wake rows only)."""
        return [row for row in self.reasons(lane)
                if row.get("kind") == "turn_ended"
                and str(row.get("reason_id") or "").startswith("dependency:")]

    def submit_watch(self, sid, payload):
        return ops.submit(str(self.roots.state), "watch", sid=sid,
                          spool_root=str(self.roots.spool), payload=payload)

    def answer(self, sid, request):
        return state_service.read_answer(Path(self.roots.spool), sid,
                                         request["request_id"])

    def watch(self, governor, sid, payload):
        request = self.submit_watch(sid, payload)
        self.tick(governor)
        return self.answer(sid, request)

    @staticmethod
    def stamp(seconds=0):
        moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class ProcessDependency(Base):
    """E-1: a child that lives as a process on the lane's lease is a dependency."""

    def test_a_live_child_process_on_the_lane_lease_is_an_open_dependency(self):
        governor, sid = self.start_lane()
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        self.assertTrue(row is not None and row["lease_id"],
                        "the lane's session names no lease")
        child = subprocess.Popen(
            [sys.executable, "-c", "import time\ntime.sleep(120)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (child.kill(), child.wait(timeout=30)))
        created = ifc.process_creation_time(child.pid)
        self.assertIsNotNone(created, "the child's creation time is unreadable")
        governor.leases().add_process(
            row["lease_id"], ifc.ProcessIdentity(child.pid, created),
            role="child")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sessions WHERE parent_sid=?",
                              (sid,)).fetchone()[0], 0,
            "the fixture was meant to have no child session row")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report)
        self.assertIsNotNone(effect, report.turns)
        self.assertEqual(effect["effect"]["kind"], "resume", effect)
        self.assertIn("pid:%d" % child.pid,
                      str(effect["effect"].get("reason_id")), effect)
        # a second tick: the same one resume, nothing twice
        self.tick(governor)
        mine = self.dependency_reasons()
        self.assertEqual(len(mine), 1, mine)
        self.assertEqual(mine[0]["state"], "pending", mine)


class ClosedChild(Base):
    """E-2 (states): every state a shipped closer writes closes the child."""

    def test_a_child_closed_by_any_shipped_closer_is_not_open(self):
        import child_sessions
        import upkeep
        self.assertEqual(tuple(child_sessions.END_STATES),
                         ("closed", "missing", "ended"),
                         "one list of end states, where the states are defined")
        self.assertEqual(tuple(upkeep.ENDED), tuple(child_sessions.END_STATES),
                         "a second list of end states")
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-closed", state="closed")
        self.open_child(governor, sid, "child-missing", state="missing")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        self.assertIsNone(self.last_effect(report), report.turns)
        self.assertEqual(self.dependency_reasons(), [],
                         "a closed child was counted as open")


class OneResume(Base):
    """E-2 (the count): one resume per dependency; a child that never ends holds."""

    def _held_lane(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-never")
        self.end_turn(governor, sid)
        first = self.tick(governor)
        effect = self.last_effect(first)
        self.assertEqual(effect["effect"]["kind"], "resume", effect)
        self.end_turn(governor, sid)          # the resumed turn ends, the child runs
        second = self.tick(governor)
        return governor, sid, first, second

    def test_the_same_child_is_resumed_once_then_the_lane_is_held_and_named(self):
        import reasons as reasons_module
        governor, sid, first, second = self._held_lane()
        effect = self.last_effect(second)
        self.assertIsNotNone(effect, second.turns)
        self.assertEqual(effect["effect"]["kind"], "held", effect)
        self.assertIn("child-never", str(effect["effect"].get("why")), effect)
        held = second.turns["woken"].get("held") or []
        self.assertEqual(len(held), 1, second.turns["woken"])
        pages = [one for one in second.pages
                 if one.get("code") == "dependency_stall"]
        self.assertTrue(pages, "the stall paged nothing: %s" % (second.pages,))
        self.assertTrue(reasons_module.held(self.conn, LANE),
                        "the lane with a child that never ends is not held")
        # a third turn: nothing twice and nothing withdrawn
        self.end_turn(governor, sid)
        third = self.tick(governor)
        again = [one for one in third.pages
                 if one.get("code") == "dependency_stall"
                 and one.get("state") == "delivered"]
        self.assertEqual(again, [], "the stall paged twice: %s" % (third.pages,))
        self.assertEqual(len(self.dependency_reasons()), 1,
                         "a second resume was recorded: %s"
                         % (self.dependency_reasons(),))

    def test_the_child_ending_releases_the_hold(self):
        import reasons as reasons_module
        governor, sid, first, second = self._held_lane()
        self.assertTrue(reasons_module.held(self.conn, LANE))
        self.close_child(governor, "child-never")
        self.end_turn(governor, sid)
        self.tick(governor)
        self.assertFalse(reasons_module.held(self.conn, LANE),
                         "a good turn after the child ended kept the hold")


class FiredWatch(Base):
    """E-3: a watch that has fired is spent and silences nothing."""

    def test_a_fired_watch_is_spent_and_silences_nothing(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        # a watch whose deadline has passed, on its row (the verb refuses a past
        # deadline; a real one becomes past by time passing)
        reasons_module.arm_watch(governor.store(), self.conn, LANE, "w-due",
                                 "2000-01-01T00:00:00Z")
        self.end_turn(governor, sid)           # the lane is idle: its reasons are read
        fired = self.tick(governor)
        due = [row for row in self.reasons()
               if row.get("reason_id") == "watch:w-due"
               and row.get("kind") == "watch_due"]
        self.assertEqual(len(due), 1, due)
        self.assertEqual(reasons_module.watches(self.conn, LANE), [],
                         "the fired watch is still armed")
        # the watch has fired; a turn that ends with a child open is not
        # silenced by the spent watch: it is a stall and is resumed
        self.open_child(governor, sid, "child-later")
        self.end_turn(governor, sid)
        later = self.tick(governor)
        effect = self.last_effect(later)
        self.assertIsNotNone(effect, later.turns)
        self.assertEqual(effect["effect"]["kind"], "resume", effect)
        self.assertTrue(any(str(one.get("reason_id")) == "watch:w-due"
                            for one in fired.dispatch.get("woken") or ())
                        or any(str(one.get("reason_id")) == "watch:w-due"
                               for one in later.dispatch.get("woken") or ()),
                        "the fired watch never woke its lane: %s / %s"
                        % (fired.dispatch.get("woken"),
                           later.dispatch.get("woken")))
        self.tick(governor)
        self.assertEqual(len(self.dependency_reasons()), 1,
                         self.dependency_reasons())


class Deadline(Base):
    """E-4: a deadline, in the future, within the source's horizon, own lane."""

    def test_a_watch_without_a_deadline_is_refused(self):
        governor, sid = self.start_lane()
        answer = self.watch(governor, sid, {"watch_id": "w-none"})
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.ARGUMENT_MISSING, answer)
        self.assertEqual(gov_kit.events(self.conn, "watch"), [],
                         "a watch was armed without a deadline")

    def test_a_deadline_in_the_past_is_refused(self):
        governor, sid = self.start_lane()
        answer = self.watch(governor, sid,
                            {"watch_id": "w-past",
                             "deadline": "2000-01-01T00:00:00Z"})
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID, answer)
        self.assertEqual(gov_kit.events(self.conn, "watch"), [])

    def test_a_deadline_beyond_the_plan_cap_is_refused_naming_it(self):
        governor, sid = self.start_lane()
        answer = self.watch(governor, sid,
                            {"watch_id": "w-9999",
                             "deadline": "9999-12-31T23:59:59Z"})
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID, answer)
        detail = str((answer.payload or {}).get("detail") or "")
        self.assertIn("GOV-6", detail,
                      "the refusal does not name the source of its bound: %r"
                      % (detail,))
        self.assertEqual(gov_kit.events(self.conn, "watch"), [])

    def test_the_config_narrows_the_horizon(self):
        governor, sid = self.start_lane(host_ttl_seconds=600)
        answer = self.watch(governor, sid,
                            {"watch_id": "w-config",
                             "deadline": self.stamp(seconds=3600)})
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID, answer)
        detail = str((answer.payload or {}).get("detail") or "")
        self.assertIn("host_ttl_seconds", detail, detail)
        self.assertEqual(gov_kit.events(self.conn, "watch"), [])

    def test_a_watch_naming_another_lane_is_refused(self):
        governor, sid = self.start_lane()
        answer = self.watch(governor, sid,
                            {"watch_id": "w-other",
                             "deadline": self.stamp(seconds=600),
                             "scope": LANE_B})
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID, answer)
        self.assertEqual(gov_kit.events(self.conn, "watch"), [],
                         "a watch was armed on a lane the asker did not name")


class UnreadableDeadline(Base):
    """E-5: an unreadable deadline is named, wakes its lane, and stops no one."""

    def _two_lanes(self):
        other = dict(gov_kit.TARGET)
        other.update(key="t-2", lane=LANE_B, tracker_ticket=OTHER_TICKET,
                     selection={"keys": [OTHER_TICKET]})
        governor = self.governor(targets=[dict(gov_kit.TARGET), other])
        report = self.tick(governor)
        sids = {one["lane"]: one["session_id"]
                for one in report.dispatch.get("started") or ()}
        self.assertIn(LANE, sids, report.dispatch)
        self.assertIn(LANE_B, sids, report.dispatch)
        return governor, sids

    def _unreadable_watch(self, governor, lane, watch_id="w-bad"):
        import state_schema  # noqa: F401 - the store the governor opened
        store = governor.store()
        conn = store.connection()
        revision = store.current_revision(conn, "watch", lane)
        store.append(conn, ifc.Event(
            event_id="watch:%s:%s" % (lane, watch_id), kind="note",
            entity_type="watch", entity_id=lane, at=governor.now(),
            payload={"watch_id": watch_id, "state": "armed",
                     "deadline": "not-a-timestamp", "at": governor.now()}),
            revision)

    def test_an_unreadable_deadline_is_named_wakes_and_the_tick_goes_on(self):
        governor, sids = self._two_lanes()
        self._unreadable_watch(governor, LANE)
        self.end_turn(governor, sids[LANE])
        self.end_turn(governor, sids[LANE_B])
        report = self.tick(governor)
        refused = [one for one in report.turns["turns"]
                   if one.get("state") == "refused"]
        self.assertEqual(refused, [], "the turn scan refused a lane: %s"
                         % (report.turns,))
        # the tick went on for the other lane in the same pass
        self.assertTrue(any(one.get("lane") == LANE_B
                            for one in report.dispatch.get("woken") or ()),
                        "the other lane was not woken: %s"
                        % (report.dispatch.get("woken"),))
        self.assertFalse([one for one in report.dispatch.get("refused") or ()
                          if "reasons cannot be read" in str(one.get("detail"))],
                         report.dispatch.get("refused"))
        # the row is named: its reason says the deadline cannot be read
        mine = [row for row in self.reasons()
                if row.get("reason_id") == "watch:w-bad"
                and row.get("kind") == "watch_due"]
        self.assertEqual(len(mine), 1, mine)
        self.assertIn("cannot be read", str(mine[0].get("detail")), mine)
        # the reason waits for the lane's own turn: it wakes it once, after
        self.end_turn(governor, sids[LANE])
        self.end_turn(governor, sids[LANE_B])
        nxt = self.tick(governor)
        self.assertTrue(any(str(one.get("reason_id")) == "watch:w-bad"
                            for one in nxt.dispatch.get("woken") or ()),
                        "the unreadable watch did not wake its lane: %s"
                        % (nxt.dispatch.get("woken"),))
        # a second tick: one reason, and the spent watch wakes nothing again
        again = self.tick(governor)
        self.assertEqual(len([row for row in self.reasons()
                              if row.get("reason_id") == "watch:w-bad"
                              and row.get("kind") == "watch_due"]), 1)
        self.assertFalse(any(str(one.get("reason_id")) == "watch:w-bad"
                             for one in again.dispatch.get("woken") or ()),
                         again.dispatch.get("woken"))


class QuestionStreak(Base):
    """E-6: dependency resumes do not count as question turns."""

    def test_dependency_resumes_do_not_count_as_questions(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-1")
        self.end_turn(governor, sid)
        first = self.tick(governor)
        self.assertEqual(self.last_effect(first)["effect"]["kind"], "resume")
        self.close_child(governor, "child-1")
        self.open_child(governor, sid, "child-2")
        self.end_turn(governor, sid)
        second = self.tick(governor)
        self.assertEqual(self.last_effect(second)["effect"]["kind"], "resume")
        # the first real question after two dependency resumes is inside the
        # limit: it is woken, not held
        self.end_turn(governor, sid, text="Should I proceed with option A?")
        third = self.tick(governor)
        effect = self.last_effect(third)
        self.assertEqual(effect["effect"]["kind"], "resume", effect)
        self.assertTrue(str(effect["effect"]["reason_id"]).startswith(
            "question:"), effect)
        self.assertFalse(reasons_module.held(self.conn, LANE),
                         "the first question was held: %s" % (third.turns,))


if __name__ == "__main__":
    unittest.main()
