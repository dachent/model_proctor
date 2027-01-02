#!/usr/bin/env python3
"""A record the train left at `merged` is the train's own, not an outside merge.

The clause (plan R24, MRG-3; the outside reader's defect 3): *a merge the train
made and did not finish read-back is never paged as a merge outside the train, is
named in the tick's report as waiting for the train's read-back, and the next
train settles it as it does today.* The reader paused the shipped train right
after it persisted `merged`, killed it before the read-back, reflected the
physical merge in the fixture's own host listing, and the tick delivered an
outside-merge page for the train's own merge.

The node runs the shipped train for real on a bare remote (a batch of two lands,
so the merge stands), then puts the record back to the state a kill in that
window leaves -- `merged`, no read-back -- and reflects the two merges in the
platform's own listing. One tick is the real `Governor.tick()` (the shipped one,
in process, because the tick's public JSON omits the bar's own answer), and what
it did to the owner is read from the durable tracker and from a second tick of
the shipped command. The settle is the train's own `_reconcile`.

Run: python -m unittest test_crash_train_merged -v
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

import test_crash_governor_batch as batch  # noqa: E402
import test_crash_governor_kit as kit  # noqa: E402
import test_crash_governor_train as trained  # noqa: E402

import merge_train  # noqa: E402
import platform_double  # noqa: E402
import train as train_module  # noqa: E402

#: The base this bar's train lands into (the batch world's own).
BASE = batch.BASE_REF
#: The instant the platform states for the two merges, and the one this hook's
#: own read starts from: the merges are news, not history.
WHEN = "2026-12-27T00:00:00Z"
EARLY = "2026-12-01T00:00:00Z"


class MergedWorld(trained.BatchWorld):
    """The batch world whose record the train left in the merge's window."""

    def records_folder(self):
        """The folder the product's own reader names for this train."""
        return train_module.records_of(self.body["bar"]["train"])

    def leave_the_record_at_merged(self):
        """The record as a kill between the merge and its read-back leaves it."""
        store = merge_train.RecordStore(self.records_folder())
        records = store.all_records()
        if len(records) != 1:
            raise AssertionError("the batch left %d records" % (len(records),))
        record = records[0]
        store.complete(record, state="merged", landed=False, readback=None)
        back = merge_train.RecordStore(self.records_folder()).all_records()[0]
        if back.get("state") != "merged":
            raise AssertionError("the record did not stay merged: %r" % (back,))
        return back

    def reflect_the_merges(self):
        """The platform's own listing says both members are merged into the base."""
        state = platform_double.load(self.host_path)
        for number in (1, 2):
            state.merge_now(number, merged_at=WHEN)
        platform_double.save(state, self.host_path)
        return [one for one in state.prs.values()
                if str(one.get("state") or "").lower() in ("merged", "closed")]

    def seed_the_read_bound(self):
        """The hook's own starting point, as an earlier tick wrote it."""
        path = Path(self.roots.state) / "bar-drift.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"bar": {"merged_from": {BASE: EARLY}},
                                    "drift": {}}, sort_keys=True),
                        encoding="utf-8")
        return path

    def pages(self, code=None):
        """The page comments the far side holds, optionally for one code."""
        prefix = "bvh:page:bar:"
        rows = [row for row in self.tracker_rows()
                if str(row.get("key") or "").startswith(prefix)]
        if code is not None:
            rows = [row for row in rows
                    if str(row.get("key") or "").startswith(prefix + code + ":")]
        return rows

    def settle_by_the_train(self):
        """The shipped train's own reconcile, on the record that was left."""
        repo = merge_train.ScratchRepo(
            str(self.remote), Path(self.tmp) / "announced-scratch")
        host = merge_train.LocalGitHost(str(self.remote),
                                        runs_dir=str(Path(self.tmp) / "train-runs"),
                                        base_ref=BASE)
        train = merge_train.MergeTrain(host, None, repo, BASE, land=True,
                                       records_dir=self.records_folder())
        report = {"pages": [], "recovered": []}
        try:
            train._reconcile(report)
        finally:
            repo.close()
        self.announced = report
        return merge_train.RecordStore(self.records_folder()).all_records()[0]


    def tick_in_process(self):
        """One tick of the shipped governor, run in this process.

        The tick's public JSON omits the bar's own answer, so the report object is
        what says how the bar named a record. The bytecode-cache prefix this
        session may carry is taken back for the call: the governor refuses to run
        under one, and a process tick gets a clean environment.
        """
        import tick
        saved_prefix = sys.pycache_prefix
        saved_env = __import__("os").environ.pop("PYTHONPYCACHEPREFIX", None)
        sys.pycache_prefix = None
        governor = tick.Governor(self.config_body())
        try:
            return governor.run_tick()
        finally:
            governor.close()
            sys.pycache_prefix = saved_prefix
            if saved_env is not None:
                __import__("os").environ["PYTHONPYCACHEPREFIX"] = saved_env


class MergedRecord(unittest.TestCase):
    """One batch that landed, a record left at `merged`, and the tick that sees it."""

    def test_a_record_left_at_merged_is_the_trains_own(self):
        world = MergedWorld()
        self.addCleanup(world.close)
        world.run_train()
        self.assertEqual(world.trained([1, 2]).get("state"), "landed",
                         "the shipped train did not land the batch")
        self.assertEqual(world.merged(), [1, 2],
                         "the batch does not stand on the base")
        # the kill: the merge is persisted, the read-back did not happen and the
        # run printed nothing -- the bytes `start_script` leaves at its start
        record = world.leave_the_record_at_merged()
        world.loss_report()
        world.reflect_the_merges()
        world.seed_the_read_bound()

        note = world.tick_once()               # the recovery tick, as shipped
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.pages("outside_train_merge"), [],
                         "the train's own merge was paged as an outside one: %r"
                         % ([one.get("key") for one in world.pages()],))
        self.assertFalse((Path(world.roots.state) / "train-run.json").is_file(),
                         "the killed run's marker stands after its end was read")

        governor_report = world.tick_in_process()
        bar = governor_report.bar or {}
        train = bar.get("train") or {}
        self.assertEqual(train.get("waiting"), [1, 2],
                         "the record left at merged is not named as waiting for "
                         "the train's read-back: %r" % (train,))
        self.assertEqual(bar.get("merged_outside"), [],
                         "the train's own merge is still read as an outside one: "
                         "%r" % (bar.get("merged_outside"),))
        self.assertTrue(train.get("not_started"),
                        "an empty queue that starts nothing is not named: %r"
                        % (train,))
        self.assertEqual(record.get("state"), "merged",
                         "a tick settled a record for the train: %r" % (record,))
        self.assertEqual(world.pages("outside_train_merge"), [],
                         "the owner was paged for the train's own merge: %r"
                         % ([one.get("key") for one in world.pages()],))

        settled = world.settle_by_the_train()
        self.assertEqual(settled.get("state"), "landed", settled)
        self.assertIs(settled.get("readback", {}).get("on_base"), True, settled)

        note = world.tick_once()               # the shipped command, after it
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [1, 2],
                         "the settled record is not attributed: %r"
                         % (world.landed(),))
        self.assertEqual(world.pages("outside_train_merge"), [],
                         "the settled batch was paged as an outside merge")
        self.assertEqual(world.merged(), [1, 2], "the base moved")


if __name__ == "__main__":
    unittest.main()
