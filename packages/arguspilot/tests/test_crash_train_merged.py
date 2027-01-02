#!/usr/bin/env python3
"""A record the train left at `merged` is settled by the shipped tick's own run.

The clause (plan R24, MRG-3; the outside reader's defects 1 and 8): *a merge the
train made and did not finish read-back is never paged as a merge outside the
train, is named in the tick's report as waiting for the train's read-back, and a
batch that is not settled gets settled.* The reader paused the shipped train
right after it persisted `merged`, killed it before the read-back, reflected the
physical merge in the fixture's own host listing, and the tick delivered an
outside-merge page for the train's own merge. Then he showed the other half: with
an empty queue the record was never settled at all -- the shipped empty-queue
path started nothing, and only a run that happened to have work did the
reconcile.

The node runs the shipped train for real on a bare remote (a batch of two lands,
so the merge stands), then puts the record back to the state a kill in that
window leaves -- `merged`, no read-back -- and reflects the two merges in the
platform's own listing. Two ticks of the real `Governor.tick()` follow: the first
reads the killed run's end (the report the kill left is empty) and names the
record's members as waiting; the second starts the train in its reconcile-only
form -- the same lease, the same command, nothing to merge -- and the record is
settled by that run, not by a private call to the reconciler. A third tick, the
shipped command, attributes the batch.

Run: python -m unittest test_crash_train_merged -v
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

    def the_record(self):
        """The batch record the train left, as the store holds it."""
        found = merge_train.RecordStore(self.records_folder()).all_records()
        if len(found) != 1:
            raise AssertionError("the batch left %d records" % (len(found),))
        return found[0]

    def leave_the_record_at_merged(self):
        """The record as a kill between the merge and its read-back leaves it."""
        store = merge_train.RecordStore(self.records_folder())
        record = store.all_records()[0]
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
        """The hook's own starting point, as an earlier tick wrote it.

        The facts about merges are kept under the digest of the repository and
        base they belong to (`bar/train.records_home`), so the seed asks the
        product for that digest rather than spelling a scope here.
        """
        path = Path(self.roots.state) / "bar-drift.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        scope = train_module.records_home(self.body["bar"]["train"])
        path.write_text(json.dumps(
            {"bar": {"scopes": {scope: {"merged_from": {BASE: EARLY}}}},
             "drift": {}}, sort_keys=True), encoding="utf-8")
        return path

    def marker(self):
        """The run's marker: the file a tick reads an end of a run from."""
        return Path(self.roots.state) / train_module.RUN_NAME

    def pages(self, code=None):
        """The page comments the far side holds, optionally for one code."""
        prefix = "bvh:page:bar:"
        rows = [row for row in self.tracker_rows()
                if str(row.get("key") or "").startswith(prefix)]
        if code is not None:
            rows = [row for row in rows
                    if str(row.get("key") or "").startswith(prefix + code + ":")]
        return rows

    def tick_in_process(self):
        """A ticket for one live governor of the shipped class, and its own close.

        A run started by a `--once` child dies with the job it was put in, so a
        tick whose run has to end is this one: `gov/tick.Governor`, the shipped
        class, kept open while its child works. The bytecode-cache prefix this
        session may carry is taken back for the calls: the governor refuses to run
        under one, and a process tick gets a clean environment.
        """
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


class MergedRecord(unittest.TestCase):
    """One batch that landed, a record left at `merged`, and the ticks that see it."""

    def test_a_record_left_at_merged_is_the_trains_own(self):
        world = MergedWorld()
        self.addCleanup(world.close)
        world.run_train()
        self.assertEqual(world.the_record().get("state"), "landed",
                         "the shipped train did not land the batch")
        self.assertEqual(world.merged(), [1, 2],
                         "the batch does not stand on the base")
        # the kill: the merge is persisted, the read-back did not happen and the
        # run printed nothing -- the bytes `start_script` leaves at its start
        record = world.leave_the_record_at_merged()
        world.loss_report()
        world.reflect_the_merges()
        world.seed_the_read_bound()

        governor, shut = world.tick_in_process()
        try:
            first = governor.run_tick()        # the killed run's end, as shipped
            bar = first.bar or {}
            train = bar.get("train") or {}
            self.assertEqual(train.get("waiting"), [1, 2],
                             "the record left at merged is not named as waiting "
                             "for the train's read-back: %r" % (train,))
            self.assertEqual(bar.get("merged_outside"), [],
                             "the train's own merge is read as an outside one: "
                             "%r" % (bar.get("merged_outside"),))
            self.assertFalse(world.marker().is_file(),
                             "the killed run's marker stands after its end was "
                             "read")
            self.assertEqual(world.pages("outside_train_merge"), [],
                             "the owner was paged for the train's own merge: %r"
                             % ([one.get("key") for one in world.pages()],))
            second = governor.run_tick()       # nothing to merge: the reconcile
            started = (second.bar or {}).get("train") or {}
            self.assertEqual(started.get("state"), "started",
                             "an empty queue with a record not settled starts "
                             "nothing: %r" % (started,))
            settled = kit.wait_for(
                lambda: world.the_record().get("state") == "landed",
                timeout=240, interval=0.2)
        finally:
            shut()
        self.assertTrue(settled,
                        "the shipped tick never settled the record: %r"
                        % (world.the_record(),))
        settled_record = world.the_record()
        self.assertIs(settled_record.get("readback", {}).get("on_base"), True,
                      settled_record)
        self.assertNotEqual(record.get("state"), "landed",
                            "the fixture's record was landed before the run")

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
