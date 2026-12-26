#!/usr/bin/env python3
"""S7b-1's unit twin of the smoke: two kills of the real governor process.

`tests/smoke/smoke_s7b1.py` is the full run (60 kills, the hang, the clock, the
settle); it takes minutes and is not part of the unit suite. This is its small
twin: the same driver, the same real process, two cases and fewer ticks, so the
kill-and-restart path stays under test on every CI run. The session checks are
the smoke's own; on a runner whose components do not pass the seat preflight no
lane starts, and the twin says so (`started_lane`) instead of passing silently.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_smoke_kill.py" -v
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
if str(_HERE / "smoke") not in sys.path:
    sys.path.insert(0, str(_HERE / "smoke"))

import smoke_s7b1  # noqa: E402


class Kills(unittest.TestCase):
    """A kill inside a tick, then the restart's checks on the real process."""

    def _args(self, seed):
        return SimpleNamespace(seed=seed, reply_delay=1.0, keep=False,
                               warm=1, restarts=2, count=0)

    def test_a_kill_inside_a_tick_leaves_a_store_the_restart_can_finish(self):
        case, measured = smoke_s7b1.run_case(1, "tick", 4201, self._args(4201))
        self.assertEqual(case.faults, [], measured)
        self.assertEqual(measured["integrity"], "ok", measured)
        self.assertEqual(measured["chain"], "ok", measured)
        self.assertEqual(measured["cas"]["inconsistent"], 0)
        self.assertEqual(measured["cas"]["duplicate"], 0)
        self.assertEqual(measured["keys"], measured["comments"],
                         "one comment per key: %r" % (measured,))
        self.assertEqual(measured["heartbeat"], "fresh", measured)
        self.assertEqual(measured["pages"]["comments"], 0, measured)
        self.assertLessEqual(measured["host_sessions"], 1, measured)
        self.assertIn("started_lane", measured)
        # J6: the child process was given the kit's room, not the machine's
        self.assertGreaterEqual(int(measured.get("free_bytes") or 0),
                                50 * 2 ** 30, measured)


if __name__ == "__main__":
    unittest.main()
