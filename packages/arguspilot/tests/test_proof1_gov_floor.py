#!/usr/bin/env python3
"""GOV-1#3 on the smoke's own tick: the lane floor is met on every tick, not by the
end of the run.

The audit (recut rc-1) found the named test green while dispatch was restricted to
one target on the first tick: the smoke had four eligible items and a floor of
three, and the assertion permitted two consecutive shortfalls. So the floor is
read per tick here, from the ledger the tick itself wrote: the slots held when the
tick decided (`busy`), plus the lanes the same tick started (`started`), against
the work that stood ready and the cap -- every tick, first to last.

The case is the shipped smoke case (`smoke_s7b2.CASES["floor"]`): the governor runs
as its own process each tick, through the release definition's own command.

Red when a tick leaves a slot empty while ready work stands above the floor.
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402  (the core/gov/tests paths, as every package fixture)

SMOKE = _HERE / "smoke"
if str(SMOKE) not in sys.path:
    sys.path.insert(0, str(SMOKE))

import smoke_s7b2  # noqa: E402

#: The case's seed and size: six items over six lanes, two of them failing their
#: target's config, four eligible; four ticks, so every tick of the run is judged.
SEED = 4306
ITEMS = 6
TICKS = 4


class Floor(unittest.TestCase):
    """One smoke run, read tick by tick."""

    def test_the_floor_is_met_on_every_tick(self):
        """Red: the first tick starts one lane and the floor is 3."""
        root = Path(tempfile.mkdtemp(prefix="proof-floor-"))
        try:
            report, passed = smoke_s7b2.CASES["floor"](root, SEED, TICKS,
                                                       machine=True,
                                                       items=ITEMS)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        ticks = report["per_tick"]
        seen = report["dispatch"]
        self.assertEqual(len(ticks), TICKS, ticks)
        self.assertEqual(len(seen), TICKS, seen)
        for tick, ran in zip(ticks, seen):
            held = int(tick["busy"]) + len(ran["started"])
            demand = min(int(tick["ready"]), int(tick["cap"]))
            self.assertGreaterEqual(
                held, demand,
                "tick %s: %s slot(s) held and %s started, against %s ready "
                "and a cap of %s (%s)"
                % (tick["tick"], tick["busy"], len(ran["started"]),
                   tick["ready"], tick["cap"], ran))
        self.assertTrue(passed, report)


if __name__ == "__main__":
    unittest.main()
