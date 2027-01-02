#!/usr/bin/env python3
"""A page about the end of a run is owed until it stands.

The clause (plan R24; the outside reader's defect 5): *a page the writer refuses
is not silence and not a loss.* The reader made the file tracker refuse only the
train-failure comment for a real lease failure: the tick named that refusal once,
removed the marker, and delivered zero train-failure comments. Restoring delivery
and running an idle tick produced no retry and no comment -- the condition had
been read as told because its page had been attempted.

The node runs the shipped command (`gov/tick.py --config <file> --once`) as a
process whose far side refuses that one comment (the tracker's `comment`,
wrapped for that child alone: a real refusal of a real write). The child ends, so
the doubt its half-written intent leaves is a dead process's; the run's marker may
go, and the page it is owed must be in the state file in the same save. Delivery
is then the shipped class again and the command is run twice: the owed page is
sent once, and the tick after it owes nothing.

Run: python -m unittest test_crash_train_owed -v
"""
import json
import sqlite3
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
import test_crash_governor_kit as kit  # noqa: E402,F401 - a base by name
import test_crash_train_marker as marker_world  # noqa: E402

#: The launcher that refuses one comment: its pid, the far side's own refusal of
#: every body naming it, then the shipped tick's main -- nothing of the page path
#: is played here.
REFUSING = '''"""the launcher: the far side refuses one comment, then the tick."""
import os
import sys
sys.path[:0] = %(paths)r
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
import durable_tracker
_original = durable_tracker.JsonTracker.comment


def comment(tracker, key, body, intent_key):
    if %(word)r in str(body):
        raise RuntimeError("the far side refused this comment")
    return _original(tracker, key, body, intent_key)


durable_tracker.JsonTracker.comment = comment
import tick
raise SystemExit(tick.main(sys.argv[2:]))
'''


class OwedWorld(marker_world.MarkerWorld):
    """The marker world, with one child whose far side refuses a comment."""

    def tick_that_refuses(self, word="train_failed"):
        """One shipped tick, in a process whose far side will not take the page."""
        original = self.launcher.read_text(encoding="utf-8")
        self.launcher.write_text(REFUSING % {"paths": marker_world.PATHS,
                                             "word": word}, encoding="utf-8")
        try:
            return self.tick_once()
        finally:
            self.launcher.write_text(original, encoding="utf-8")

    def owed(self):
        """The pages the state file says are owed, as it keeps them."""
        path = Path(self.roots.state) / "bar-drift.json"
        try:
            body = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        return list((body.get("bar") or {}).get("owed") or [])

    def the_window_passed(self, code="bvh:page:bar:train_failed:"):
        """The refused attempt is older than the writer's own settle window.

        `core/remote_writes` will not write a key again until its window has
        passed since the attempt returned (`SETTLE_MINIMUM`, two minutes by
        default), and a node may not sleep them: the attempt's own instant is
        moved back, which is the fact the clock states an hour later. Nothing of
        the writer's rule is changed -- only the time it reads.
        """
        conn = sqlite3.connect(str(self.db), timeout=30)
        try:
            conn.execute(
                "UPDATE remote_write_results SET written_at=? WHERE intent_id "
                "IN (SELECT intent_id FROM remote_write_intents WHERE key LIKE ?)",
                ("2026-12-20T00:00:00Z", code + "%"))
            conn.commit()
        finally:
            conn.close()


class Delivered(unittest.TestCase):
    """Defect 5: a refused end-of-run page is kept, retried, then removed."""

    def test_the_runs_page_is_owed_until_it_stands(self):
        world = OwedWorld()
        self.addCleanup(world.close)
        world.hold_the_lease()
        world.end_a_run()
        self.assertTrue(world.marker().is_file(), "the failed run left no marker")

        note = world.tick_that_refuses()       # the end is read; its page refused
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertFalse(world.marker().is_file(),
                         "the run's marker stands although its end was read")
        self.assertEqual(world.pages("train_failed"), [],
                         "the far side took a comment it was told to refuse")
        owed = world.owed()
        self.assertEqual(len(owed), 1,
                         "the refused page was not kept in the state file in the "
                         "same save as the run's end: %r" % (owed,))
        self.assertEqual(str(owed[0].get("code")), "train_failed",
                         "what is owed does not name the condition: %r" % (owed,))

        # the next tick asks again: the writer has not yet given up on its own
        # attempt (its window is two minutes), so the page is still owed and the
        # tick says the attempt is in doubt rather than losing it
        note = world.tick_once()
        self.assertEqual(note["returncode"], 0, "the second tick did not finish: "
                         "%s" % (note["stderr"][-1500:],))
        self.assertEqual(len(world.owed()), 1,
                         "a page the writer could not yet take was dropped: %r"
                         % (world.owed(),))
        self.assertEqual(world.pages("train_failed"), [],
                         "a page the writer had not taken was reported as done")

        world.the_window_passed()              # the writer's own settle window
        note = world.tick_once()               # delivery is back, as shipped
        self.assertEqual(note["returncode"], 0, "the third tick did not finish: "
                         "%s" % (note["stderr"][-1500:],))
        pages = world.pages("train_failed")
        self.assertEqual(len(pages), 1,
                         "the page owed at the end of the run was never sent: %r"
                         % ([one.get("key") for one in world.pages()],))
        self.assertEqual(world.owed(), [],
                         "the page stands and is still owed: %r" % (world.owed(),))
        note = world.tick_once()               # and it is not sent again
        self.assertEqual(note["returncode"], 0, "the fourth tick did not finish: "
                         "%s" % (note["stderr"][-1500:],))
        self.assertEqual([one["id"] for one in world.pages("train_failed")],
                         [one["id"] for one in pages],
                         "the page that stood was sent a second time")


if __name__ == "__main__":
    unittest.main()
