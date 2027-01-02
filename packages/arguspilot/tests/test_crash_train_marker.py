#!/usr/bin/env python3
"""The run's marker: unreadable is held, and it goes only once its page stands.

The clause (plan R24; the outside reader's defects 2, 4 and 7): *an unreadable
marker stays and is paged, and no second train starts beside it*; *a kill between
a run's page and its marker's removal repeats the step and keeps the page single*;
and *a report of an earlier run cannot mark a killed run successful*.

Each node runs the shipped command (`gov/tick.py --config <file> --once`) and,
where a run has to end, the shipped train script started the way the tick starts
it (`bar/train.start_script`) on the queue the tick writes. The tracker is the
durable file tracker, so the page a tick delivers outlives the process.

Run: python -m unittest test_crash_train_marker -v
"""
import json
import os
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_batch as batch  # noqa: E402
import test_crash_governor_kit as kit  # noqa: E402

import merge_train  # noqa: E402
import train as train_module  # noqa: E402

#: The base this bar's train lands into (the batch world's own).
BASE = batch.BASE_REF
#: The marker the tick reads a run from.
MARKER = "train-run.json"
#: The launcher's own path list: the kit's, plus the bar's folder for `train`.
PATHS = list(kit.PATHS) + [str(_PKG / "bar")]


#: The launcher that holds the window open: its pid, then `train._drop` blocked
#: **before** the removal -- the instant between a run's page and its marker.
PAUSED = '''"""the launcher: its pid, the removal held open, then the tick."""
import os
import sys
import time
sys.path[:0] = %(paths)r
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
import train
_orig = train._drop


def _drop(path):
    with open(%(held)r, "w", encoding="utf-8") as handle:
        handle.write(str(path))
    time.sleep(%(seconds)r)
    return _orig(path)


train._drop = _drop
import tick
raise SystemExit(tick.main(sys.argv[2:]))
'''


class MarkerWorld(batch.BatchWorld):
    """The batch world with the train's own marker and report in reach."""

    def marker(self):
        return Path(self.roots.state) / MARKER

    def report_path(self):
        """The report file the marker names: the run's own, never a fixed name."""
        try:
            body = json.loads(self.marker().read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        path = str(body.get("report") or "")
        return Path(path) if path else None

    def hold_the_lease(self):
        """Another live process holds the remote-write lease: the run refuses."""
        lease = Path(self.body["bar"]["train"]["lease"])
        lease.parent.mkdir(parents=True, exist_ok=True)
        lease.write_text(json.dumps({
            "owner": "the crash fixture's own process", "pid": os.getpid(),
            "pid_created": merge_train._pid_created(os.getpid()),
            "created": 1.0}), encoding="utf-8")
        return lease

    def end_a_run(self, body=None, timeout=180, kill=False):
        """The shipped starter on a queue of one member: a run that ends.

        With `kill`, the run is killed the instant the marker names it, before
        it has printed anything: the window a lost report leaves.
        """
        state_root = Path(self.roots.state)
        queue = state_root / "train-queue.json"
        queue.parent.mkdir(parents=True, exist_ok=True)
        entry = merge_train.QueueEntry(1, batch.MEMBERS[0],
                                       head_sha=self.heads[batch.MEMBERS[0]])
        queue.write_text(json.dumps(train_module.queue_document([entry])),
                         encoding="utf-8")
        block = dict(self.body["bar"]["train"], **(body or {}))
        proc = train_module.start_script(block, str(queue), str(state_root),
                                         timeout_s=120)
        self.runs.append(proc)
        if kill:
            proc.kill()
        proc.wait(timeout=timeout)
        return proc

    def pages(self, code=None):
        """The page comments the far side holds, optionally for one code."""
        prefix = "bvh:page:bar:"
        rows = [row for row in self.tracker_rows()
                if str(row.get("key") or "").startswith(prefix)]
        if code is not None:
            rows = [row for row in rows
                    if str(row.get("key") or "").startswith(prefix + code + ":")]
        return rows

    def train_pages(self):
        """Every page the bar made for a train condition, by its key."""
        return [one["key"] for one in self.pages("train_failed")
                + self.pages("train_timeout") + self.pages("adapter_unknown")]


class Held(unittest.TestCase):
    """Defect 2: an unreadable marker is held and paged, never stepped over."""

    def test_an_unreadable_marker_stays_and_is_paged(self):
        world = MarkerWorld()
        self.addCleanup(world.close)
        marker = world.marker()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('{"pid": 4242, "created_at": "13', encoding="utf-8")
        cut = marker.read_bytes()              # the bytes a kill left behind
        note = world.tick_once()               # the shipped command
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertTrue(marker.is_file(),
                        "the unreadable marker was removed: a second train can "
                        "start beside the run it names")
        self.assertEqual(marker.read_bytes(), cut,
                         "the unreadable marker was rewritten")
        pages = world.pages("adapter_unknown")
        self.assertEqual(len(pages), 1,
                         "the owner was not told the marker cannot be read: %r"
                         % ([one.get("key") for one in world.pages()],))
        second = world.tick_once()             # and the next tick says it once
        self.assertEqual(second["returncode"], 0, "the second tick did not "
                         "finish: %s" % (second["stderr"][-1500:],))
        self.assertEqual([one["id"] for one in world.pages("adapter_unknown")],
                         [one["id"] for one in pages],
                         "the next tick wrote a second page for the same marker")
        self.assertTrue(marker.is_file(), "the marker was removed by a tick")


class Between(unittest.TestCase):
    """Defect 4: a kill between the page and the removal repeats nothing."""

    def arm_pause(self, world, seconds=90.0):
        world.held = Path(world.tmp) / "the-marker-window"
        (Path(world.tmp) / "launcher.py").write_text(
            PAUSED % {"paths": PATHS, "held": str(world.held),
                      "seconds": float(seconds)}, encoding="utf-8")
        return world.held

    def test_a_kill_after_the_page_loses_neither_it_nor_the_marker(self):
        world = MarkerWorld()
        self.addCleanup(world.close)
        world.hold_the_lease()
        world.end_a_run()
        self.assertTrue(world.marker().is_file(),
                        "the failed run left no marker")
        held = self.arm_pause(world)
        proc = world.start(once=True)
        self.assertTrue(kit.wait_for(lambda: held.is_file(), timeout=180,
                                     interval=0.05),
                        "the tick never reached the marker's removal")
        killed = world.kill(proc)
        self.assertNotEqual(killed["returncode"], 0,
                            "the tick was not killed: %s" % (killed,))
        pages = world.pages("train_failed")
        self.assertEqual(len(pages), 1,
                         "the run's page does not stand at the kill, so a kill "
                         "here loses it: %r"
                         % ([one.get("key") for one in world.pages()],))
        self.assertTrue(world.marker().is_file(),
                        "the marker went before its page stood")
        note = world.tick_once()               # the step repeated, as shipped
        self.assertEqual(note["returncode"], 0, "the second tick did not "
                         "finish: %s" % (note["stderr"][-1500:],))
        self.assertEqual([one["id"] for one in world.pages("train_failed")],
                         [one["id"] for one in pages],
                         "the repeated step wrote a second page for one run")
        self.assertFalse(world.marker().is_file(),
                         "the marker stands after its page stood and it was "
                         "read again")


class Earlier(unittest.TestCase):
    """Defect 7: an earlier run's report does not make a killed run successful."""

    def test_an_earlier_runs_report_marks_no_killed_run_done(self):
        world = MarkerWorld()
        self.addCleanup(world.close)
        world.end_a_run(body={"land": False})
        earlier = world.report_path()
        self.assertIsNotNone(earlier, "the ended run named no report")
        first_bytes = earlier.read_bytes()
        self.assertTrue(first_bytes, "the first run printed no report")
        note = world.tick_once()
        self.assertEqual(note["returncode"], 0, "the first tick did not "
                         "finish: %s" % (note["stderr"][-1500:],))
        # a second run, started the way the tick starts one, killed before it
        # prints; then the first run's exact bytes stand where the first run
        # put them
        second = world.end_a_run(body={"land": False}, kill=True)
        self.assertIsNotNone(second, "the second run was not started")
        self.assertNotEqual(second.returncode, 0, "the second run was not "
                            "killed: %r" % (second.returncode,))
        earlier.write_bytes(first_bytes)
        note = world.tick_once()               # the shipped command
        self.assertEqual(note["returncode"], 0, "the third tick did not "
                         "finish: %s" % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [], "the killed run landed something")
        pages = world.pages("adapter_unknown")
        self.assertEqual(len(pages), 1,
                         "the killed run was read as its earlier run's success: "
                         "no page says its end cannot be read (the pages are %r)"
                         % ([one.get("key") for one in world.pages()],))


if __name__ == "__main__":
    unittest.main()
