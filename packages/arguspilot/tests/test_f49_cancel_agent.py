#!/usr/bin/env python3
"""F-49#1: the stop's cancel names the agent it means (GOV-4#2).

GOV-4 (plan row 59, R20): for a lane in a host session, stop is the host's cancel
"for that session, **its agent** and its background work". The host's own call
takes the agent: `POST /api/v1/sessions/{id}:cancel` has an optional `agent_id`
in its body (`packages/arguspilot/host_api_table.json`), and SES-1 addresses a
session's own subagents as agents inside it, not as sessions.

The shipped stop sent `{"include_background": true}` and no agent
(`gov/stop.py`), and the double ignored the field, so "the cancel named no agent"
could not be seen by any node: a cancel that reached every agent of the session
read as one that reached the lane's. This file's session holds two agents — the
lane's own (`main`, the agent the adapter reads that session's turns by) with a
running turn and a queued prompt, and another agent of the same session with a
turn of its own. One operator cancel, through the shipped tick:

  * the cancel request carries the lane's agent id;
  * the lane's own work ends (its turn interrupted, its queue gone);
  * the other agent's turn is still running — the cancel reached one agent;
  * the stop does not read that as quiet: what still stands is named, and the
    episode gives up rather than closing over it.

The cut this file was written against — `gov/stop.py`: `host.cancel(sid,
agent=agents.get(sid))` -> `host.cancel(sid)` — leaves the other agent's turn
ended: the whole session was cancelled.

Run: python -m unittest test_f49_cancel_agent -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_upkeep as upkeep_tests  # noqa: E402
import test_survivors_tree as tree_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import session_host  # noqa: E402

LANE = tree_tests.LANE
SID = "session_lane"
OTHER = "reviewer"
LANE_AGENT = session_host.DEFAULT_AGENT


class TwoAgents(GovCase):
    """One session, the lane's agent and another agent of the same session."""

    until_closed = upkeep_tests.Base.until_closed
    cancel = upkeep_tests.Base.cancel
    answer = upkeep_tests.Base.answer
    stop_row = tree_tests.Base.stop_row
    lease = tree_tests.Base.lease

    def lane_with_two_agents(self, governor):
        """The lane's session: its own work, and a second agent's turn."""
        fake = governor.host.fake
        fake.drop_queue_on_cancel = False      # host 2.10.1's own behaviour
        fake.add(SID, ">> " + LANE, metadata={"bvh_lane": LANE})
        self.conn.execute(
            "INSERT INTO sessions(sid, parent_sid, name, lane, state, lease_id "
            ", agent_id) VALUES(?, NULL, ?, ?, 'active', ?, ?)",
            (SID, ">> " + LANE, LANE, self.lease(governor, SID).lease_id,
             LANE_AGENT))
        self.conn.commit()
        # the lane's own agent: a turn, and a prompt queued behind it
        governor.host.prompt(SID, "the lane's own work", "p-lane-1")
        governor.host.prompt(SID, "queued behind it", "p-lane-2")
        # another agent of the same session, with a turn of its own
        fake.add_agent(SID, OTHER, "p-other-1", "the other agent's work")
        self.assertTrue(fake.sessions[SID].get("turn"),
                        "the fixture's lane turn never started")
        self.assertTrue(fake.sessions[SID]["others"][OTHER].get("turn"),
                        "the fixture's other agent has no turn")
        return SID

    def cancels(self, governor, arrived=0):
        return [one for one in governor.host.fake.requests[arrived:]
                if ":cancel" in str(one.get("path"))]

    def test_a_cancel_for_one_agent_leaves_another_agent_running(self):
        governor = self.governor()
        sid = self.lane_with_two_agents(governor)
        fake = governor.host.fake
        arrived = len(fake.requests)
        self.cancel(governor)
        self.until_closed(governor, seconds=60.0)
        final = self.stop_row(governor)

        asks = self.cancels(governor, arrived)
        self.assertTrue(asks, "the stop cancelled nothing at all")
        named = {(one.get("body") or {}).get("agent_id") for one in asks}
        self.assertEqual(named, {LANE_AGENT},
                         "the cancel named no agent, so it names every agent of "
                         "the session: %r" % (sorted(named),))

        lane = fake.sessions[sid]
        self.assertIsNone(lane.get("turn"), "the lane's own turn still runs")
        self.assertEqual(list(lane.get("queued") or ()), [],
                         "the lane's own queue outlived the stop")
        self.assertEqual([one.get("outcome") for one in lane["turns"]],
                         ["interrupted"], lane["turns"])

        other = lane["others"][OTHER]
        self.assertIsNotNone(other.get("turn"),
                             "the cancel for the lane's agent ended another "
                             "agent's turn of the same session: %r" % (other,))
        self.assertEqual(final.get("state"), "given_up",
                         "the stop closed over an agent of the session that "
                         "still works: %r" % (final,))
        self.assertFalse((final.get("proven") or {}).get("quiet"), final)
        failures = [str(one) for one in final.get("failures") or ()]
        self.assertTrue([one for one in failures if sid in one],
                        "the stop does not name the session that still works: %r"
                        % (failures,))


if __name__ == "__main__":
    unittest.main()
