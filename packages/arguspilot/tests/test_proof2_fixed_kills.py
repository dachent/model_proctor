#!/usr/bin/env python3
"""PLN-3 "kills at fixed fixture states": a second state, before the write lands.

The reviewer's rows (lanes/s1/recut-rc-2.md, PLN-3#1 and #5) said the named
process-kill fixtures both interrupted a page after its comment had landed, so
one fixed fixture state was exercised. This node holds the tracker's own write
lock, so the tick's page is fixed **after its intent row and before its object
lands**: the process is killed there, and what the restart must do is the other
half of LED-4's crash rule — no object is ever claimed, the row is never
CONFIRMED as a landing, and past the settle window it ends NOT_FOUND ("may be
written again"), never a silent confirmation of a write nobody made.

Run: python -m unittest test_proof2_fixed_kills -v
"""
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
if str(_HERE / "smoke") not in sys.path:
    sys.path.insert(0, str(_HERE / "smoke"))

import test_tick_kill  # noqa: E402  (its World; no TestCase is bound here)


def hold(path):
    """Hold the tracker's write lock, the way a second writer does."""
    import msvcrt
    handle = open(str(path), "a+b")
    for _attempt in range(50):
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return handle
        except OSError:
            time.sleep(0.02)
    handle.close()
    raise RuntimeError("the tracker's lock could not be held")


def release(handle):
    import msvcrt
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    handle.close()


class BeforeTheWriteLands(unittest.TestCase):
    def setUp(self):
        self.world = test_tick_kill.World()
        self.addCleanup(self.world.close)

    def intent_rows(self):
        return self.world.rows(
            "SELECT i.intent_id, i.key, i.state, r.outcome FROM "
            "remote_write_intents i LEFT JOIN remote_write_results r ON "
            "r.intent_id = i.intent_id WHERE i.kind='page'")

    def test_a_kill_after_the_intent_and_before_the_object_is_never_confirmed(self):
        world = self.world
        world.start_host()
        world.tracker.finish(test_tick_kill.TICKET, "DONE")
        self.assertEqual(world.tick()["rc"], 0, "the warm tick refused")
        changed = Path(world.roots.release) / "gov" / "tick.py"
        installed = changed.read_text(encoding="utf-8")
        changed.write_text(installed + "# changed by the fixed-state test\n",
                           encoding="utf-8")
        world.config(delay=0.0)
        before = len(world.pages())
        lock = hold(str(world.tracker_path) + ".lock")
        try:
            proc = world.spawn()
            deadline = time.time() + 60
            rows = []
            try:
                while time.time() < deadline:
                    rows = [one for one in self.intent_rows()
                            if str(one["key"]).startswith(
                                "bvh:page:release_changed:")]
                    if rows:
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(rows, "the tick never wrote its intent row")
                # the state is fixed: the intent row is written and the tracker
                # holds no page for it, because this process holds the lock the
                # write needs
                self.assertEqual(len(world.pages()), before,
                                 "the page landed while the lock was held")
                self.assertIsNone(proc.poll(), "the tick finished before the "
                                               "kill")
                proc.kill()
                proc.wait(timeout=30)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=30)
                for handle in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        handle.close()
                    except (OSError, ValueError, AttributeError):
                        pass
        finally:
            release(lock)
        self.assertNotEqual(proc.returncode, 0,
                            "the process finished before the kill")
        (killed,) = [one for one in self.intent_rows()
                     if str(one["key"]).startswith("bvh:page:release_changed:")]
        self.assertIn(str(killed["state"]), ("WRITTEN", "OUTCOME_UNKNOWN"),
                      killed)
        self.assertEqual(len(world.pages()), before, "a page landed")
        # the condition is gone when the governor comes back; the open intent is
        # the only thing left to settle
        changed.write_text(installed, encoding="utf-8")
        world.config(delay=0.0)
        first = world.tick()
        self.assertEqual(first["rc"], 0, first)
        after = [one for one in self.intent_rows()
                 if one["intent_id"] == killed["intent_id"]][0]
        self.assertNotEqual(str(after["outcome"]), "LANDED",
                            "a write that never landed was claimed")
        self.assertEqual(len(world.pages()), before, "a page landed")
        # past the settle window the row ends NOT_FOUND: the key may be written
        # again, and nothing was confirmed as a landing
        second = world.tick(offset=130.0)
        self.assertEqual(second["rc"], 0, second)
        final = [one for one in self.intent_rows()
                 if one["intent_id"] == killed["intent_id"]][0]
        self.assertEqual(str(final["outcome"]), "NOT_FOUND", final)
        self.assertNotEqual(str(final["state"]), "CONFIRMED", final)
        self.assertEqual(len(world.pages()), before,
                         "a write the governor never made was claimed")


if __name__ == "__main__":
    unittest.main()
