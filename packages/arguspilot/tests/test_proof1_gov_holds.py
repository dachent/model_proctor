#!/usr/bin/env python3
"""AUT-1#5 on the real tick: a hold gates its own scope and the lead's other work
is dispatched while it stands.

The audit (recut rc-1) found the state command naming the other ticket and every
governor dispatch blocked by an active hold, with the named tests green. So the
node is one tick with two targets: one whose ticket the hold names, and one the
hold does not reach. The same tick must gate the first and start the second --
neither a tick that starts both nor a tick that starts neither answers the row.

Red when any active hold is read as gating every target, or when a hold on one
ticket stops the work beside it.
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import hold_eval  # noqa: E402
import interfaces as ifc  # noqa: E402


class Held(GovCase):
    """One hold, two targets, one tick."""

    def target(self, key, lane, ticket):
        body = dict(gov_kit.TARGET)
        body.update(key=key, lane=lane, tracker_ticket=ticket,
                    selection={"keys": [ticket]})
        return body

    def hold(self, governor, scope):
        return governor.register().place_hold(
            scope, "an unmet release predicate", "github:comment:1",
            (ifc.HoldPredicate("time", due_at="2030-01-01T00:00:00"),))

    def test_the_held_ticket_waits_and_the_work_beside_it_is_dispatched(self):
        """Red: the hold stops every target, or gates nothing at all."""
        governor = self.governor(targets=[self.target("t-held", "s7b/b", "PROJ-1"),
                                          self.target("t-free", "s7b/a", "PROJ-2")])
        held = self.hold(governor, "PROJ-1")
        self.assertEqual([one.hold_id
                          for one in hold_eval.active(governor.register())],
                         [held.hold_id], "the hold did not stand")
        report = self.tick(governor)
        started = sorted(one["target"] for one in report.dispatch["started"])
        self.assertEqual(started, ["t-free"], report.dispatch)
        ready = {one["target"]: one for one in report.dispatch["ready"]}
        self.assertIn("t-held", ready, report.dispatch)
        self.assertEqual(ready["t-held"].get("gated_by"), held.hold_id,
                         report.dispatch)
        self.assertNotIn("gated_by", ready.get("t-free") or {}, report.dispatch)
        self.assertEqual([one.hold_id
                          for one in hold_eval.active(governor.register())],
                         [held.hold_id], "the hold did not survive the tick")

    def test_a_hold_on_another_ticket_leaves_both_dispatches_alone(self):
        """Red: a hold on work this project does not carry stops its neighbours."""
        governor = self.governor(targets=[self.target("t-a", "s7b/a", "PROJ-1"),
                                          self.target("t-b", "s7b/b", "PROJ-2")])
        self.hold(governor, "PROJ-9")
        report = self.tick(governor)
        started = sorted(one["target"] for one in report.dispatch["started"])
        self.assertEqual(started, ["t-a", "t-b"], report.dispatch)


if __name__ == "__main__":
    unittest.main()
