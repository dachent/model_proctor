#!/usr/bin/env python3
"""GOV-6 and GOV-5 at the tick: its own reading pauses, a dead route refuses (hole 9).

Two rules were shown only at their modules and at the dispatch stage with a
hand-built report. Here the **tick** takes both inputs itself:

* `tick.reading_now` answers a reading below the disk floor, so `caps.pause` runs
  on the tick's own reading and nothing starts; its twin, room enough, starts;
* the seat table the configuration installs names a route whose model the roster
  does not carry, so the installed preflight refuses the start with its own code
  and the refusal names the dead leg.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_tick_cap_seat.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, _HERE)

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import quota  # noqa: E402
import tick  # noqa: E402

TARGET = "t-1"
DEAD = "fake/retired-model"


class Floor(GovCase):
    def _with_reading(self, free_bytes):
        measured = tick.reading_now
        original = getattr(measured, "_bvh_original", measured)

        def reading_now(*args, **kwargs):
            return dict(original(*args, **kwargs), free_bytes=free_bytes)

        reading_now._bvh_original = original
        tick.reading_now = reading_now
        self.addCleanup(setattr, tick, "reading_now", measured)
        return reading_now

    def test_a_reading_below_the_floor_pauses_the_tick(self):
        self._with_reading(quota.DISK_FLOOR - 1)
        governor = self.governor()
        report = self.tick(governor)
        self.assertEqual(report.dispatch.get("state"), "paused", report.dispatch)
        self.assertEqual(report.dispatch.get("started"), [], report.dispatch)
        decision = (report.dispatch.get("pause") or {})
        self.assertTrue(decision.get("paused"), decision)
        self.assertIn("disk", str(decision.get("reasons") or decision), decision)
        self.assertEqual(governor.host.fake.sessions, {},
                         "a paused tick started a lane")

    def test_the_twin_with_room_starts(self):
        self._with_reading(quota.DISK_FLOOR + 10 ** 10)
        governor = self.governor()
        report = self.tick(governor)
        self.assertNotEqual(report.dispatch.get("state"), "paused",
                            report.dispatch)
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("target") == TARGET]
        self.assertTrue(started, report.dispatch)


class DeadRoute(GovCase):
    #: A table the configuration installs: the orchestrator's only leg names a
    #: model the kit's roster does not carry (a dead route).
    TABLE = {"seats": {"orchestrator": {
        "model_scoped": False, "routes": [{"model": DEAD}]}}}

    def test_a_dead_route_in_the_installed_table_refuses_the_start(self):
        import gov
        import preflight
        # the machine reads as its lock says, on a runner without the Kimi app
        # too: the dead route is then the only reason left to refuse
        seen = {name: {"version": one["version"], "sha256": one.get("sha256")}
                for name, one in preflight.load_lock()["components"].items()}
        self.addCleanup(setattr, preflight, "observe_all", preflight.observe_all)
        preflight.observe_all = lambda environ=None: dict(seen)
        self.addCleanup(gov.register, "seats", None)
        governor = self.governor(seats=False, seats_table=self.TABLE)
        self.assertIsNotNone(gov.hook("seats"), "the table was installed")
        report = self.tick(governor)
        refused = [one for one in report.dispatch.get("refused") or ()
                   if one.get("target") == TARGET]
        self.assertTrue(refused, report.dispatch)
        self.assertEqual(refused[0].get("code"), ifc.CHECK_REFUSED, refused)
        self.assertIn(DEAD, str(refused[0]), refused)
        self.assertNotIn("does not match its lock", str(refused[0]), refused)
        self.assertEqual(report.dispatch.get("started"), [], report.dispatch)
        self.assertEqual(governor.host.fake.sessions, {},
                         "a dead route started a lane")


if __name__ == "__main__":
    unittest.main()
