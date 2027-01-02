#!/usr/bin/env python3
"""GOV-2 R23/R24 on the real governor tick: a child that outlives the wrapper,
the one resume, the watched twin, and the deadline that fires from the row.

The lane's turn ends (the host says so) while a child session it started is still
open. That open dependency is the fact the tick reads (`child_sessions`,
`liveness.complete`): the wrapper's exit is not completion. Without an armed
watch the turn is resumed once (`liveness.resume`); with one it sleeps, and the
watch's own deadline — on the row, whatever happened to the watcher — wakes the
lane once (`liveness.watch_due` through `reasons.collect`). A child list that
cannot be read is held and named, never a resume on a guess.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o12_liveness.py" -v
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
import gov_kit  # noqa: E402
import ops  # noqa: E402
import reasons as reasons_module  # noqa: E402
from gov_kit import GovCase  # noqa: E402

LANE = "s7a/lane-a"


class Base(GovCase):
    def start_lane(self):
        governor = self.governor()
        report = self.tick(governor)
        return governor, report.dispatch["started"][0]["session_id"]

    def open_child(self, governor, parent_sid, sid="child-1"):
        conn = governor.store().connection()
        conn.execute(
            "INSERT INTO sessions(sid, name, lane, parent_sid, state) "
            "VALUES(?, ?, ?, ?, 'active')",
            (sid, ">> " + LANE, LANE, parent_sid))
        conn.commit()

    def end_turn(self, governor, sid, text="I passed it on; the child carries it."):
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-dependency", {"content": [{"type": "text",
                                                       "text": text}]})
        fake.finish(sid, "completed")

    def reasons(self, kind=None):
        rows = [json.loads(row["payload"]) for row in
                gov_kit.events(self.conn, "wake_reason")]
        if kind is not None:
            rows = [row for row in rows if row.get("kind") == kind]
        return rows

    def submit_watch(self, sid, watch_id, deadline):
        return ops.submit(str(self.roots.state), "watch", sid=sid,
                          spool_root=str(self.roots.spool),
                          payload={"watch_id": watch_id,
                                   "deadline": deadline})

    @staticmethod
    def stamp(minutes=0):
        moment = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Stall(Base):
    def test_a_wrapper_that_exits_while_its_child_lives_is_a_stall_resumed_once(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid)
        self.end_turn(governor, sid)
        report = self.tick(governor)
        found = [row for row in report.turns["turns"] if row.get("effect")]
        self.assertEqual(len(found), 1, report.turns["turns"])
        one = found[0]
        self.assertEqual(one["effect"]["kind"], "resume", one)
        self.assertIn("child you started", one["effect"]["text"], one)
        self.assertTrue(str(one["effect"]["reason_id"]).startswith("dependency:"),
                        one)
        mine = [row for row in self.reasons("turn_ended")
                if str(row.get("reason_id") or "").startswith("dependency:")]
        self.assertEqual(len(mine), 1, mine)
        self.assertEqual(mine[0]["state"], "pending", mine)
        # a second tick: the same record, nothing twice and nothing withdrawn
        self.tick(governor)
        mine = [row for row in self.reasons("turn_ended")
                if str(row.get("reason_id") or "").startswith("dependency:")]
        self.assertEqual(len(mine), 1, mine)
        self.assertEqual(mine[0]["state"], "pending", mine)

    def test_a_turn_with_no_open_child_records_no_dependency_resume(self):
        governor, sid = self.start_lane()
        self.end_turn(governor, sid)
        report = self.tick(governor)
        self.assertEqual([row for row in report.turns["turns"]
                          if row.get("effect")], [], report.turns)
        self.assertEqual([row for row in self.reasons()
                          if str(row.get("reason_id") or "").startswith(
                              "dependency:")], [])

    def test_an_unreadable_child_list_is_held_and_named(self):
        import child_sessions
        governor, sid = self.start_lane()
        self.end_turn(governor, sid)
        real = child_sessions.open_children

        def unreadable(conn, parent_sid):
            raise RuntimeError("the child sessions cannot be read")

        child_sessions.open_children = unreadable
        try:
            report = self.tick(governor)
        finally:
            child_sessions.open_children = real
        found = [row for row in report.turns["turns"] if row.get("effect")]
        self.assertEqual(len(found), 1, report.turns["turns"])
        one = found[0]
        self.assertEqual(one["effect"]["kind"], "held", one)
        named = report.turns["woken"].get("named") or []
        self.assertEqual(len(named), 1, report.turns["woken"])
        self.assertEqual(named[0]["code"], "adapter_unknown", named)
        self.assertEqual([row for row in self.reasons()
                          if str(row.get("reason_id") or "").startswith(
                              "dependency:")], [], "held, not resumed")


class Watched(Base):
    def test_the_watched_twin_sleeps_until_its_deadline_fires(self):
        governor, sid = self.start_lane()
        self.submit_watch(sid, "w-sleeps", self.stamp(minutes=10))
        self.tick(governor)                     # the watch is armed on its row
        self.open_child(governor, sid)
        self.end_turn(governor, sid)
        report = self.tick(governor)
        found = [row for row in report.turns["turns"] if row.get("effect")]
        self.assertEqual(len(found), 1, report.turns["turns"])
        one = found[0]
        self.assertEqual(one["effect"]["kind"], "watches", one)
        self.assertEqual([row for row in self.reasons()
                          if str(row.get("reason_id") or "").startswith(
                              ("dependency:", "watch:"))], [],
                         "the watched twin sleeps")
        # a watch already past its deadline in the ledger wakes the lane once
        # (the verb refuses a past deadline now; the row is the shipped store's)
        reasons_module.arm_watch(governor.store(), self.conn, LANE, "w-due",
                                 self.stamp(minutes=-1))
        report = self.tick(governor)
        mine = [row for row in self.reasons("watch_due")
                if row.get("reason_id") == "watch:w-due"]
        self.assertEqual(len(mine), 1, mine)
        self.assertEqual(mine[0]["state"], "pending", mine)
        self.assertTrue(any(row.get("reason_id") == "watch:w-due"
                            for row in report.dispatch.get("woken") or ()),
                        report.dispatch.get("woken"))
        self.tick(governor)
        mine = [row for row in self.reasons("watch_due")
                if row.get("reason_id") == "watch:w-due"]
        self.assertEqual(len(mine), 1, mine)
        self.assertEqual(mine[0]["state"], "pending", mine)


if __name__ == "__main__":
    unittest.main()
