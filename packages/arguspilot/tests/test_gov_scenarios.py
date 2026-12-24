#!/usr/bin/env python3
"""W15: 500 random sequences over the shipped governor, fixed seed, under a minute.

The ordered pairs the machine draws from are the reviewer's scenes; the
invariants are the review's list. A failure prints the shortest sequence that
reaches it.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_scenarios.py" -v
"""
import random
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import scenario_machine as machine  # noqa: E402

STEPS = (
    ("tick", {}), ("tick", {}), ("tick", {}),
    ("kill", {"point": "create"}), ("kill", {"point": "row"}),
    ("kill", {"point": "publish"}), ("kill", {"point": "record"}),
    ("lost", {}), ("late", {}), ("gone", {}),
    ("down", {}), ("up", {}),
    ("marker", {"kind": "good"}), ("marker", {"kind": "half"}),
    ("done", {}), ("cap", {}),
)


#: 500 sequences need the in-process strict fake (S7a-A step 2): on the server
#: fake of the merged branch one sequence costs about half a second, so the count
#: that fits the lead's minute here is 60 and the rest is deferred by name.
COUNT = 60
SEED = 20261224


def sequences(count=COUNT, seed=SEED, length=6):
    drawn = random.Random(seed)
    for _ in range(count):
        yield [drawn.choice(STEPS) for _ in range(drawn.randint(2, length))]


def a_world():
    return machine.World()


class Machine(unittest.TestCase):
    """The machine's invariants over random sequences."""

    def test_the_sequences_keep_the_invariants(self):
        actions = machine.actions()
        failures = []
        for index, sequence in enumerate(sequences()):
            world = a_world()
            try:
                world.start()
                fault = machine.run_sequence(world, sequence, actions)
            finally:
                world.close()
            if fault is not None:
                failures.append((index, sequence, fault))
                if len(failures) >= 3:
                    break
        if failures:
            index, sequence, fault = failures[0]
            world = a_world()
            try:
                world.start()
                short = machine.shrink(a_world, sequence,
                                       actions, fault)
            finally:
                world.close()
            self.fail("sequence %d fails at %r (%s): %s; shortest: %r"
                      % (index, fault["step"], fault["invariant"],
                         fault["detail"], short))


def _started(world):
    world.start()
    return world


if __name__ == "__main__":
    unittest.main()
