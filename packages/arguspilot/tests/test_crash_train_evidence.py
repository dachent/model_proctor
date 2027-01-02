#!/usr/bin/env python3
"""A condition ends on evidence: a start, or a run still working, is none.

The clause (plan R24; the outside reader's defect 9): *three real governor starts
and reads, with the same lease holder throughout, delivered three train-failure
comments.* The start tick sees no failure and marked the previous episode cleared
before the new run could report the still-held lease, so every attempt was a new
page for one condition.

The node drives the real `Governor.tick()` (the shipped class, kept open so the
runs it starts can end) three start-and-read cycles deep, with another live
process holding the train's lease the whole time. One condition of one base is
one page: the owner hears about the held lease once, not once per attempt.

Run: python -m unittest test_crash_train_evidence -v
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_batch as batch  # noqa: E402,F401 - a base by name
import test_crash_governor_kit as kit  # noqa: E402
import test_crash_train_marker as marker_world  # noqa: E402

import train as train_module  # noqa: E402


class LeaseWorld(marker_world.MarkerWorld):
    """The marker world whose lease another live process holds throughout."""

    def the_run_ended(self, timeout=180):
        """The run the marker names has printed its report: it has ended."""
        def ended():
            path = self.report_path()
            if path is None:
                return False
            try:
                return isinstance(json.loads(path.read_text(encoding="utf-8-sig")),
                                  dict)
            except (OSError, ValueError):
                return False
        return kit.wait_for(ended, timeout=timeout, interval=0.1)

    def tick_in_process(self):
        """A live governor of the shipped class, and its own close."""
        import tick
        saved_prefix = sys.pycache_prefix
        saved_env = os.environ.pop("PYTHONPYCACHEPREFIX", None)
        sys.pycache_prefix = None
        governor = tick.Governor(self.config_body())

        def shut():
            try:
                governor.close()
            finally:
                sys.pycache_prefix = saved_prefix
                if saved_env is not None:
                    os.environ["PYTHONPYCACHEPREFIX"] = saved_env
        return governor, shut


class Held(unittest.TestCase):
    """Defect 9: one held lease is one page, however many starts it meets."""

    def test_a_held_lease_pages_once_across_starts(self):
        world = LeaseWorld()
        self.addCleanup(world.close)
        world.hold_the_lease()
        governor, shut = world.tick_in_process()
        try:
            for cycle in (1, 2, 3):
                started = governor.run_tick()   # the start: work, and the lease
                train = (started.bar or {}).get("train") or {}
                self.assertEqual(train.get("state"), "started",
                                 "cycle %d started no run: %r" % (cycle, train))
                self.assertTrue(world.the_run_ended(),
                                "cycle %d's run never ended" % (cycle,))
                read = governor.run_tick()      # the read: what the run met
                train = (read.bar or {}).get("train") or {}
                self.assertEqual((train.get("refused") or {}).get("code"),
                                 "train_failed",
                                 "cycle %d's run did not refuse: %r"
                                 % (cycle, train))
                self.assertEqual(len(world.pages("train_failed")), 1,
                                 "cycle %d paged the still-held lease again: %r"
                                 % (cycle, [one.get("key")
                                            for one in world.pages()]))
        finally:
            shut()
        self.assertEqual(len(world.pages("train_failed")), 1,
                         "one held lease made %d pages: %r"
                         % (len(world.pages("train_failed")),
                            [one.get("key") for one in world.pages()]))


if __name__ == "__main__":
    unittest.main()
