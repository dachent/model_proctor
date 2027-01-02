#!/usr/bin/env python3
"""LED-4#5 for the fifth kind: one plan copy for one intent, and the row names it.

The clause (plan R24; the outside reader's verdict on part LED-4#5): *the
governor is killed after its plan publication and before its result row; after
the restart one remote object and one completed row exist.* The reader's refusal
of the old node was exact: it read the plan **standing now** by ticket and
checked a prefix, so a second publication for the same intent and a row pointing
at another plan both stayed green.

This node reads what the far side **allocated**: every plan copy it made under the
intent's key (`durable_tracker.JsonTracker.plan_copies` — the home keeps only the
one standing now), and it compares the completed row with the object that key
names, exactly. The kill and the restart are the shipped ones
(`test_crash_governor_producers`' own plan driver: the platform holds its reply
after the save, and the shipped tick settles).

Run: python -m unittest test_crash_plan_one_copy -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core",
              _REPO / "core" / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_producers as producers  # noqa: E402

TICKET = producers.TICKET


class OneCopy(unittest.TestCase):
    """One killed publication, one allocation, one row that names its object."""

    def test_a_plan_publication_is_one_copy_and_its_row_names_it(self):
        helper = producers.Producers(
            "test_each_produced_kind_is_one_object_and_one_row_after_the_restart")
        world, crash = helper.killed_plan_publish()
        self.addCleanup(world.close)
        self.assertEqual(crash["state_at_kill"], "WRITTEN", crash)
        key = crash["key"]
        at_kill = world.tracker.plan_copies(key)
        self.assertEqual(len(at_kill), 1,
                         "the far side allocated %d plan copies for one intent "
                         "before the kill: %r" % (len(at_kill), at_kill))

        note = world.tick_once()               # the restart, the shipped command
        self.assertEqual(note["returncode"], 0,
                         "the restart did not finish: %s"
                         % (note["stderr"][-1500:],))
        note = world.tick_once()               # and the step repeated
        self.assertEqual(note["returncode"], 0,
                         "the second tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        after = world.tracker.plan_copies(key)
        self.assertEqual(len(after), 1,
                         "the restart allocated %d plan copies for one intent: %r"
                         % (len(after), after))
        self.assertEqual(after, at_kill,
                         "the restart published the plan again under the same "
                         "intent: %r" % (after,))

        result = world.result_of(crash["intent_id"])
        self.assertEqual(str(result["outcome"]).upper(), "LANDED", result)
        self.assertIsNotNone(result["confirmed_at"], result)
        world.tracker.reload()
        answer = world.tracker.keys.get(key)
        self.assertIsNotNone(answer, "the far side names no object for the "
                                     "intent's key")
        self.assertEqual(str(result["remote_id"] or ""),
                         str(getattr(answer, "remote_id", "") or ""),
                         "the completed row names %r and the far side's own "
                         "answer for the intent's key is %r"
                         % (result["remote_id"], answer.remote_id))
        # and the copy the key answers is the one the home holds now: the row is
        # matched to the object, not to whatever plan stands next
        standing = world.tracker.plans.get(TICKET)
        self.assertIsNotNone(standing, "the home holds no plan")
        self.assertEqual([standing.locator, standing.version],
                         [after[0]["locator"], after[0]["version"]],
                         "the plan standing on the home is not the copy this "
                         "intent made: %r vs %r"
                         % ([standing.locator, standing.version], after))


if __name__ == "__main__":
    unittest.main()
