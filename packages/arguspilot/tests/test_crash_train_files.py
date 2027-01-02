#!/usr/bin/env python3
"""A run's report and stderr are its own, and one run's stay at most.

The clause (plan R24; the outside reader's defects 11 and 12): *the report and the
stderr a governor reads are the run's own* — so their names carry a fresh
allocation, not the parent's pid and a millisecond — and *a consumed run's files do
not accumulate*: three ordinary starts made six files and all six stood after the
three consuming ticks.

Two nodes: one name (the reader supplied the same start instant twice to the
shipped starter in one parent process and two real children received the same
stdout and stderr paths), and one set of files on disk across three ordinary
start-and-consume cycles. Both use the shipped starter (`bar/train.start_script`)
and the shipped command (`gov/tick.py --config <file> --once`) to consume a run.

Run: python -m unittest test_crash_train_files -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_kit as kit  # noqa: E402,F401 - a base by name
import test_crash_governor_batch as batch  # noqa: E402
import test_crash_train_marker as marker_world  # noqa: E402

import merge_train  # noqa: E402
import train as train_module  # noqa: E402


class FilesWorld(marker_world.MarkerWorld):
    """The marker world, with the run's own files in reach."""

    def run_files(self):
        """Every report and stderr standing in the state root, by name."""
        return sorted(one.name for one in
                      Path(self.roots.state).glob("train-report-*"))

    def marker_of(self, path=None):
        """The marker, as the starter wrote it."""
        return json.loads((path or self.marker()).read_text(encoding="utf-8-sig"))

    def start_at(self, moment, body=None):
        """One run started by the shipped starter at a given instant."""
        state_root = Path(self.roots.state)
        queue = state_root / "train-queue.json"
        queue.parent.mkdir(parents=True, exist_ok=True)
        entry = merge_train.QueueEntry(1, batch.MEMBERS[0],
                                       head_sha=self.heads[batch.MEMBERS[0]])
        queue.write_text(json.dumps(train_module.queue_document([entry])),
                         encoding="utf-8")
        block = dict(self.body["bar"]["train"], **(body or {"land": False}))
        proc = train_module.start_script(block, str(queue), str(state_root),
                                         now=moment, timeout_s=120)
        self.runs.append(proc)
        proc.wait(timeout=180)
        return self.marker_of()


class Named(unittest.TestCase):
    """Defect 12: one instant is not one name."""

    def test_two_starts_at_one_instant_write_two_reports(self):
        world = FilesWorld()
        self.addCleanup(world.close)
        moment = 1798857363.6639163
        first = world.start_at(moment)
        second = world.start_at(moment)
        self.assertNotEqual(first["report"], second["report"],
                            "two starts at one instant were given one report: "
                            "the second truncates the first")
        self.assertNotEqual(first["stderr"], second["stderr"],
                            "two starts at one instant were given one stderr")
        for name in ("report", "stderr"):
            path = Path(str(second[name]))
            self.assertTrue(path.is_file(), "the run's %s does not stand: %r"
                            % (name, str(path)))
            self.assertRegex(path.stem.split("-")[-1], r"^[0-9a-f]{32}$",
                             "the %s name carries no allocation of its own: %r"
                             % (name, path.name))


class Retained(unittest.TestCase):
    """Defect 11: a consumed run's files go when the next run starts."""

    def test_three_runs_leave_one_runs_files(self):
        world = FilesWorld()
        self.addCleanup(world.close)
        marker = {}
        for cycle in (1, 2, 3):
            marker = world.start_at(1798857363.0 + cycle, body={"land": False})
            note = world.tick_once()           # consumes the run's end
            self.assertEqual(note["returncode"], 0, "cycle %d's tick did not "
                             "finish: %s" % (cycle, note["stderr"][-1500:]))
            self.assertFalse(world.marker().is_file(),
                             "cycle %d's run was not consumed" % (cycle,))
        standing = world.run_files()
        self.assertEqual(len(standing), 2,
                         "three consumed runs left %d files: %r"
                         % (len(standing), standing))
        named = sorted([Path(str(marker["report"])).name,
                        Path(str(marker["stderr"])).name])
        self.assertEqual(standing, named,
                         "the files of consumed runs were kept: %r" % (standing,))


if __name__ == "__main__":
    unittest.main()
