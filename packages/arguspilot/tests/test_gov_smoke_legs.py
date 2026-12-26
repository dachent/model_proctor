#!/usr/bin/env python3
"""The smoke legs at CI size: the kinds the long smoke runs, small enough to run.

`tests/smoke/smoke_s7b1.py` is the full run (60 kills, the hang, the clock, the
settle) and `smoke_s7b2.py` the second (floor, stall, dead-man, pages); neither
is part of a suite. This file is their CI-sized twin: one case of each kind
through the same driver and the same real governor processes, with fewer ticks:

  * `remote` — the kill after the comment lands and before the reply is read
    (LED-4), whose settle is the real lookup, never a second comment for a key;
  * `db` — the store's own volume and WAL after a killed tick;
  * the hang — a suspended tick holding its lease while a second governor
    refuses to start, then the resumed tick finishing once;
  * `pages` and `deadman` (s7b2) — the suspended and restart-disabled page and
    the dead-man rule on the tracker file's own clock.

The long forms stay commands: `python packages/arguspilot/tests/smoke/
smoke_s7b1.py --count 60` and `smoke_s7b2.py --count 14`.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_smoke_legs.py" -v
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
if str(_HERE / "smoke") not in sys.path:
    sys.path.insert(0, str(_HERE / "smoke"))

import smoke_s7b1  # noqa: E402
import smoke_s7b2  # noqa: E402


class Legs(unittest.TestCase):
    """One CI-sized case of each kind.

    Where a case needs a lane (the hang's lease, the stall page) and this
    machine's lock does not pass the seat preflight (a runner without the
    components the lock names), the leg asserts that **named refusal**: nothing
    was started, and the reason is the preflight's own code. A machine whose lock
    reads clean but starts nothing fails here.
    """

    def _seat_ok(self, seat):
        state = (seat or {}).get("state") or (seat or {}).get("observed") or ""
        return state in ("read", "ok", "present")

    def _no_lane_is_the_named_refusal(self, seat, refused, what):
        self.assertFalse(self._seat_ok(seat),
                         "no lane started for %s although the seat read clean: "
                         "%r (refused %r)" % (what, seat, refused))
        self.assertTrue(refused, "no lane started for %s and no refusal named it "
                                 "(seat read %r)" % (what, seat))

    def _args(self, seed):
        return SimpleNamespace(seed=seed, reply_delay=1.0, keep=False,
                               warm=1, restarts=2, count=0)

    def _case(self, kind, seed):
        case, measured = smoke_s7b1.run_case(1, kind, seed, self._args(seed))
        self.assertEqual(case.faults, [], measured)
        self.assertEqual(measured.get("integrity"), "ok", measured)
        self.assertEqual(measured.get("chain"), "ok", measured)
        self.assertEqual((measured.get("cas") or {}).get("inconsistent"), 0,
                         measured)
        self.assertEqual((measured.get("cas") or {}).get("duplicate"), 0,
                         measured)
        return case, measured

    def test_the_remote_kill_leaves_one_comment_and_the_lookup_settles_it(self):
        case, measured = self._case("remote", 4301)
        # one comment, one key: the killed write's key is settled by the lookup
        self.assertEqual((measured.get("pages") or {}).get("comments"), 1,
                         measured.get("pages"))
        self.assertEqual(measured.get("keys"), 1, measured)
        self.assertEqual(len(case.tracker_lines()), 1, case.tracker_lines())

    def test_the_db_kind_reads_the_store_after_a_killed_tick(self):
        self._case("db", 4302)

    def test_the_hang_holds_its_lease_and_a_second_governor_refuses(self):
        measured, faults = smoke_s7b1.run_hang(self._args(4303))
        self.assertEqual(faults, [], measured)
        if not measured.get("started_lane"):
            # without a lane there is no lease to hold: the seat's own refusal is
            # what this machine can state
            self._no_lane_is_the_named_refusal(
                measured.get("seat_read"), measured.get("refused_codes"),
                "the hang's lane")
            return
        self.assertFalse(measured["second"]["rc"] == 0, measured["second"])
        self.assertTrue(measured["lease_expired_at_the_second"], measured)

    def test_the_pages_case_has_its_page_kinds(self):
        root = Path(tempfile.mkdtemp(prefix="s7b2-ci-"))
        try:
            report, passed = smoke_s7b2.CASES["pages"](root, 4304, 3)
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        if not report.get("session"):
            self._no_lane_is_the_named_refusal(
                report.get("seat_read"), report.get("refused_codes"),
                "the pages case's lane")
            return
        self.assertTrue(passed, report)

    def test_the_deadman_case_pages_once_for_one_beat(self):
        root = Path(tempfile.mkdtemp(prefix="s7b2-ci-"))
        try:
            report, passed = smoke_s7b2.CASES["deadman"](root, 4305, 2)
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        self.assertTrue(passed, report)


if __name__ == "__main__":
    unittest.main()
