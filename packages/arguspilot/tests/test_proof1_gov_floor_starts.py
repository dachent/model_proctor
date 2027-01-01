#!/usr/bin/env python3
"""GOV-1#3 (R16) on the real tick: the floor is counted from the lanes that
really started, each once, and from the lanes already held before the tick.

The audit (recut rc-2) found the smoke node green while the first tick started
two lanes against four ready items and a floor of three: its per-tick count read
the cap decision's `pending` slots beside the lanes the same tick started, so a
slot taken by this tick's own start was counted twice (2 starts read as 4).

So the node is `tick.Governor.run_tick()`, the shipped path, with four targets
ready and a cap of three. What is counted is the tick's own account of itself:
the lanes it started (`started`) and the lanes it found already running
(`running`), each lane once. Two ticks are taken: the first must start three of
the four; the second must keep the floor on the three it holds before it starts
anything. The fourth target is the cap's own "no room", named.

Red when the first tick starts fewer than three lanes while four stand ready, or
when a lane already running is not counted toward the floor, or when a lane is
counted twice.
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

#: Four items ready, three lanes allowed: the floor is three. The board's own
#: rows: PROJ-1 and PROJ-2 are open, and the kit's tracker takes two more open
#: keys with no edge between them (PROJ-3 to PROJ-5 carry the fixture's blocker
#: and its cycle, and are not used here).
CAP = dict(gov_kit.CAP, provider_max_in_flight=3)
TICKETS = ("PROJ-1", "PROJ-2", "PROJ-7", "PROJ-10")
READY = len(TICKETS)


class Floor(GovCase):
    """Four ready targets, a cap of three, and two real ticks."""

    def target(self, number):
        ticket = TICKETS[number - 1]
        body = dict(gov_kit.TARGET)
        body.update(key="t-f%d" % number, lane="s7b/f%d" % number,
                    tracker_ticket=ticket,
                    selection={"keys": [ticket]})
        return body

    def lanes(self, body, key):
        return {one.get("lane") for one in body.get(key) or ()}

    def count(self, body):
        """The lanes this tick holds: started now, or running before it."""
        started, running = self.lanes(body, "started"), self.lanes(body, "running")
        self.assertEqual(started & running, set(),
                         "a lane is started and running in one tick: %s"
                         % sorted(started & running))
        return started, running, len(started) + len(running)

    def test_the_first_tick_starts_the_floor_and_the_second_holds_it(self):
        """Red: the first tick starts two where four stand ready and the floor is 3."""
        governor = self.governor(
            targets=[self.target(number) for number in range(1, READY + 1)],
            cap=dict(CAP))
        try:
            first = self.tick(governor)
            body = first.dispatch
            started, running, held = self.count(body)
            self.assertEqual(running, set(), body)
            self.assertEqual(
                held, 3,
                "tick 1: %d lane(s) started and %d already running, against %d "
                "ready and a cap of 3 (%s)"
                % (len(started), len(running), READY, body))
            self.assertEqual(len(started), 3, body)
            # the fourth item is the cap's own word, not a silent absence
            stopped = [one for one in body.get("refused") or ()
                       if one.get("target") == "t-f4"]
            self.assertEqual(len(stopped), 1, body)
            self.assertIn(stopped[0].get("code"), ("cap_exceeded", "cap_full"),
                          stopped[0])

            second = self.tick(governor)
            body = second.dispatch
            started, running, held = self.count(body)
            self.assertEqual(
                len(running), 3,
                "tick 2: the three lanes the first tick started are not held "
                "before this tick (%s)" % (body,))
            self.assertEqual(
                started, set(),
                "tick 2: a lane the first tick started is started again (%s)"
                % (body,))
            self.assertEqual(
                held, 3,
                "tick 2: %d lane(s) held and %d started, against the floor of 3 "
                "(%s)" % (len(running), len(started), body))
        finally:
            governor.close()


if __name__ == "__main__":
    unittest.main()
