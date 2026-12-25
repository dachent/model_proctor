#!/usr/bin/env python3
"""W15: the scenario machine over the shipped governor, in the suite's own draw.

The actions, the kills, the invariants and the long draw are
`scenario_machine`'s; the suite runs 40 sequences of one fixed seed (a PR must
not carry eleven minutes of wall clock), and the 500-sequence and 2,000-sequence
runs are the machine's own CLI, which prints the shortest failing sequence:

    python packages/arguspilot/tests/scenario_machine.py --seed S --count N --length L

The host is the strict fake reached in this process, so a governor restarted
inside a sequence finds the sessions the host still holds.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_scenarios.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import scenario_machine as machine  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402

#: The suite runs a short draw: the 500-sequence run is the machine's own CLI
#: (`python scenario_machine.py --seed S --count N --length L`), which prints the
#: shortest failing sequence (X6: a PR never carries eleven minutes of wall clock).
COUNT = 40
SEED = 20261224
LENGTH = 5


def sequences(count=COUNT, seed=SEED, length=LENGTH):
    return machine.sequences(count, seed, length)


def a_world():
    return machine.World()


class Machine(unittest.TestCase):
    """The machine's invariants over random sequences, and its own cost."""

    def test_the_drawn_sequences_keep_every_invariant(self):
        summary = machine.run(COUNT, SEED, LENGTH, world_factory=a_world,
                              quiet=True)
        if summary["failing"]:
            self.fail("sequence %(sequences)d of seed %(seed)d fails: "
                      "%(invariant)s (%(detail)s); shortest: %(shortest)r"
                      % summary)

    def test_an_honest_sequence_ends_with_the_lane_closed_and_asked(self):
        """The end a good run reaches: closed by the pair, one Done ask."""
        world = a_world()
        try:
            world.code_host.create_branch("step/" + machine.LANE,
                                          adapter_doubles.HEAD_SHA, "setup-1")
            world.code_host.open_pr("step/" + machine.LANE,
                                    adapter_doubles.BASE_REF, "the lane",
                                    "a body", "setup-2")
            world.start()
            first = world.governor.run_tick()
            self.assertEqual([one["target"] for one
                              in first.dispatch["started"]], ["t-1"],
                             first.dispatch)
            sid = first.dispatch["started"][0]["session_id"]
            machine._marker(world, "good", sid)
            world.governor.run_tick()
            rows = world.session_rows()
            self.assertEqual(rows.get(sid), "closed",
                             "the session-end pair closed the lane: %r" % (rows,))
            asks = [one for one in dispatch.asks(world.conn).values()
                    if one.get("state") == "open"]
            self.assertEqual(len(asks), 1, dispatch.asks(world.conn))
            self.assertEqual(asks[0].get("lane"), machine.LANE)
        finally:
            world.close()

    def test_a_locked_marker_is_kept_for_the_next_tick(self):
        """A sharing violation is a retry, not a deletion (W9)."""
        world = a_world()
        try:
            world.start()
            world.governor.run_tick()
            path = machine._marker(world, "locked")
            world.governor.run_tick()
            self.assertTrue(path.is_file(),
                            "a marker held open is not deleted")
        finally:
            world.close()


if __name__ == "__main__":
    unittest.main()
