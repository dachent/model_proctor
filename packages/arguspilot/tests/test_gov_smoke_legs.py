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
  * `floor` (s7b2) — a few injected items at cap 3, the floor read from the
    ledger's own decisions: every free slot taken within the meter's two-tick
    window, and at least a cap's worth of lanes started;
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
import remote_writes  # noqa: E402  (smoke_s7b1 put core/ on the path)


class Legs(unittest.TestCase):
    """One CI-sized case of each kind.

    Every case runs the governor as its own process over the kit's machine
    (`gov_kit.machine_env`): the four components the seat preflight reads are
    there, so a lane starts on a runner that has no Kimi app — the hang and the
    pages are measured, not stepped around. The long commands named in the
    module's docstring keep the machine's own seat reading.
    """

    def _args(self, seed):
        return SimpleNamespace(seed=seed, reply_delay=1.0, keep=False,
                               warm=1, restarts=2, count=0, machine=True)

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
        # the killed page's row is completed by the restart: no intent is left
        # open and every one of them ended CONFIRMED (LED-4, plan R096)
        self.assertEqual(measured.get("open_intents"), 0, measured)
        self.assertEqual(set(measured.get("intents") or ()), {"CONFIRMED"},
                         measured.get("intents"))

    def test_every_writer_kind_is_killed_as_a_process_or_named(self):
        """LED-2#5/LED-4#7: the process killed for every kind a tick writes.

        The writer's table is the authority: each of its kinds is either killed
        as a governor process here (`page`), named with the world fact this smoke
        has not got (`comment`, `field_write`, `approval`, `status_write`), or
        named with its owner because no tick writes it (the train's, the
        planner's, the host's, the anchor's, custody's). A kind added to the
        table falls out of all three sets and is red; so is a second measured
        kind nobody aimed at.
        """
        measured = set(smoke_s7b1.MEASURED)
        named = set(smoke_s7b1.NOT_REACHED_HERE)
        no_tick = set(smoke_s7b1.NO_TICK_KIND)
        self.assertEqual(measured | named, set(smoke_s7b1.TICK_WRITE_KINDS))
        self.assertEqual(sorted(measured | named | no_tick),
                         sorted(remote_writes.KIND_TABLE))
        self.assertEqual((measured & named, measured & no_tick, named & no_tick),
                         (set(), set(), set()))
        self.assertEqual(sorted(measured), ["page"])
        for kind in sorted(named):
            row = smoke_s7b1.kill_kind(kind, self._args(4309))
            self.assertEqual(row["state"], "named", row)
            self.assertEqual(row["why"], smoke_s7b1.NOT_REACHED_HERE[kind], row)
        for kind in sorted(no_tick):
            row = smoke_s7b1.kill_kind(kind, self._args(4309))
            self.assertEqual(row["state"], "no_tick", row)
            self.assertEqual(row["why"], smoke_s7b1.NO_TICK_KIND[kind], row)

    def test_the_db_kind_reads_the_store_after_a_killed_tick(self):
        self._case("db", 4302)

    def test_the_hang_holds_its_lease_and_a_second_governor_refuses(self):
        measured, faults = smoke_s7b1.run_hang(self._args(4303))
        self.assertEqual(faults, [], measured)
        self.assertEqual(measured["started_lane"], 1, measured)
        self.assertFalse(measured["second"]["rc"] == 0, measured["second"])
        self.assertTrue(measured["lease_expired_at_the_second"], measured)

    def test_the_floor_case_meets_the_floor_each_tick(self):
        root = Path(tempfile.mkdtemp(prefix="s7b2-ci-"))
        try:
            report, passed = smoke_s7b2.CASES["floor"](
                root, 4306, 5, machine=True, items=6)
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(report.get("cap"), 3, report)
        self.assertEqual(len(report.get("per_tick") or ()), 5, report)
        # the floor: a free slot is taken within the meter's own window (the
        # long case allows two ticks, never a run of them), and a cap's worth of
        # lanes started — a governor that leaves slots empty is red here
        self.assertGreaterEqual(report.get("lanes_that_started"), 3, report)
        self.assertLessEqual(report.get("longest_idle_run"), 2, report)
        self.assertTrue(passed, report)

    def test_the_pages_case_has_its_page_kinds(self):
        root = Path(tempfile.mkdtemp(prefix="s7b2-ci-"))
        try:
            report, passed = smoke_s7b2.CASES["pages"](root, 4304, 3,
                                                       machine=True)
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        self.assertIsNotNone(report.get("session"), report)
        self.assertTrue(passed, report)

    def test_the_deadman_case_pages_once_for_one_beat(self):
        root = Path(tempfile.mkdtemp(prefix="s7b2-ci-"))
        try:
            report, passed = smoke_s7b2.CASES["deadman"](root, 4305, 2,
                                                         machine=True)
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        self.assertTrue(passed, report)


if __name__ == "__main__":
    unittest.main()
