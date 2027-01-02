#!/usr/bin/env python3
"""A train's run, its files and its pages stay its own (plan R24, LED-4, MRG-3).

Run: python -m unittest test_s4_train_hands -v
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _PKG.parents[1] / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_train_evidence as evidence  # noqa: E402
import test_crash_train_merged as merged  # noqa: E402

import bar_hook  # noqa: E402
import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402
import stop  # noqa: E402
import train as train_module  # noqa: E402


class Files(unittest.TestCase):
    def test_the_sweep_takes_a_runs_own_files_and_no_other(self):
        with tempfile.TemporaryDirectory() as folder:
            mine = [train_module.report_name(5.0),
                    train_module.report_name(5.0, train_module.STDERR_TAIL)]
            other = ["train-report-settings.json", "train-report-5-notes.err"]
            for name in mine + other:
                (Path(folder) / name).write_text("{}", encoding="utf-8")
            train_module.prune_runs(folder)
            self.assertEqual(sorted(one.name for one in Path(folder).iterdir()),
                             sorted(other))


class Once(unittest.TestCase):
    def test_single_ticks_settle_a_batch_left_at_merged(self):
        world = merged.MergedWorld()
        self.addCleanup(world.close)
        world.run_train()
        world.leave_the_record_at_merged()
        world.loss_report()
        world.reflect_the_merges()
        world.seed_the_read_bound()
        for turn in ("read the end", "start the settle", "read the settle"):
            note = world.tick_once()
            self.assertEqual(note["returncode"], 0,
                             (turn, note["stderr"][-1500:]))
        self.assertEqual(world.the_record().get("state"), "landed",
                         "the run a single tick started died with it")
        self.assertEqual(world.landed(), [1, 2])
        self.assertEqual(world.pages("outside_train_merge"), [])


class Verdict(unittest.TestCase):
    def test_a_run_that_died_without_a_verdict_cures_no_condition(self):
        world = evidence.LeaseWorld()
        self.addCleanup(world.close)
        world.hold_the_lease()
        for killed in (False, True, False):
            world.end_a_run(kill=killed)
            note = world.tick_once()
            self.assertEqual(note["returncode"], 0, note["stderr"][-1500:])
            self.assertEqual(len(world.pages("train_failed")), 1)


class Limit(unittest.TestCase):
    def test_a_run_past_its_limit_is_ended_by_a_later_tick(self):
        world = evidence.LeaseWorld()
        self.addCleanup(world.close)
        governor, shut = world.tick_in_process()
        try:
            proc = stop.start([sys.executable, "-c", "import time; time.sleep(90)"])
            self.addCleanup(proc.wait, 5)
            self.addCleanup(proc.kill)
            governor._train_proc = proc        # as the tick that started it left it
            marker = Path(world.roots.state) / train_module.RUN_NAME
            marker.write_text(json.dumps({
                "pid": proc.pid,
                "created_at": ifc.process_creation_time(proc.pid),
                "started_at": time.time() - 60, "timeout_s": 1,
                "report": str(marker.parent / train_module.report_name(1)),
                "stderr": ""}), encoding="utf-8")
            governor.run_tick()
            governor.run_tick()
            self.assertIsNotNone(proc.poll(), "the run past its limit runs on")
        finally:
            shut()


    def test_a_single_tick_says_its_train_passed_the_limit(self):
        world = evidence.LeaseWorld()
        self.addCleanup(world.close)
        world.body["bar"]["train"]["timeout_s"] = 1
        governor, shut = world.tick_in_process()
        try:
            proc = stop.start([sys.executable, "-c", "import time; time.sleep(90)"])
            governor._train_proc = proc
            marker = Path(world.roots.state) / train_module.RUN_NAME
            marker.write_text(json.dumps({
                "pid": proc.pid,
                "created_at": ifc.process_creation_time(proc.pid),
                "started_at": time.time(), "timeout_s": 1,
                "report": str(marker.parent / train_module.report_name(1)),
                "stderr": ""}), encoding="utf-8")
            governor.wait_train()
            proc.kill()                        # what the process's exit does
            proc.wait(5)
        finally:
            shut()
        note = world.tick_once()
        self.assertEqual(note["returncode"], 0, note["stderr"][-1500:])
        self.assertEqual((len(world.pages("train_timeout")),
                          len(world.pages("adapter_unknown"))), (1, 0))


class Whose(unittest.TestCase):
    """Two repositories behind one state file: each owner hears of their own."""

    def hook(self, folder, name, page):
        hook = bar_hook.Hook(
            host=None, account="bar-app", page=page, state_path=str(Path(folder) / "bar.json"),
            train={"remote": "C:/far/%s.git" % name, "branch": "integration/x"})
        hook._load()                           # as the shipped tick reads it
        return hook

    def test_a_page_is_its_own_repositorys(self):
        said = []

        def refuses(reason, key):
            raise ifc.InterfaceRefused("Tracker", "comment", ifc.ADAPTER_UNKNOWN)

        def takes(reason, key):
            said.append((reason.detail, key))

        reason = refusal.make("train_failed", "integration/x", "about a")
        with tempfile.TemporaryDirectory() as folder:
            first = self.hook(folder, "a", refuses)
            first._page(reason)
            first._save()
            other = self.hook(folder, "b", takes)
            other._retry_owed()
            self.assertEqual(said, [], "b's owner was told of a's failure")
            other._page(refusal.make("train_failed", "integration/x", "about b"))
            other._save()
            back = self.hook(folder, "a", takes)
            back._retry_owed()
            self.assertEqual([one[0] for one in said], ["about b", "about a"])
            self.assertNotEqual(said[0][1], said[1][1],
                                "two repositories' pages are one page")


if __name__ == "__main__":
    unittest.main()
