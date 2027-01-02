#!/usr/bin/env python3
"""A merge the read bound withheld as waiting is never passed by that bound.

The clause (plan R24, MRG-3; the outside reader's defect 1): *a merge merged
outside the train is told to the owner once* — and a merge this bar held back
because the train's own record had not settled it is not lost when a **newer**
merge enters the listing first. The reader killed a train after its record store
returned from beginning a batch; the record was pending and neither PR stood on
the bare base. With no newer merge the next run marked the old batch not landed
and the next read paged PR 1 once. When a newer merge entered the listing first,
the tick paged that merge and advanced its watermark; after identical
reconciliation the tick never revisited PR 1. The comparison advanced past rows
withheld as waiting (`gov/bar_hook._outside`).

The node runs the shipped command (`gov/tick.py --config <file> --once`) over the
batch fixture's real bare remote: the train block is its dry form, the pending
record is the train's own (`core/merge_train.RecordStore`), and the two merges
are the platform's own rows. The record's end is the fixture's, written the way
the train writes it -- a reconcile completing the record `not_landed`.

Run: python -m unittest test_crash_train_bound -v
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
import test_crash_train_records as records  # noqa: E402

import merge_train  # noqa: E402
import platform_double  # noqa: E402
import train as train_module  # noqa: E402

#: The base this bar's train lands into (the batch world's own).
BASE = batch.BASE_REF
#: The merge the record withholds, and a newer one that enters the listing first.
WHEN = "2026-12-27T00:00:00Z"
LATER = "2026-12-28T00:00:00Z"
#: The instant this hook's own read starts from: both merges are news, not history.
EARLY = "2026-12-01T00:00:00Z"
#: A pull request nobody's record names: the newer merge of the listing.
OTHER = 7


class BoundWorld(records.RecordsWorld):
    """The record world with two merges on the platform's merged side."""

    def pending_record(self, numbers, composed_sha):
        """One batch record as the train begins it, before its merge is decided."""
        store = merge_train.RecordStore(self.folder_for())
        record = {"batch": 1, "base_ref": BASE, "base_sha": self.base_sha,
                  "state": "pending",
                  "merges": [{"number": int(one), "head": self.heads[
                      batch.MEMBERS[int(one) - 1]]} for one in numbers],
                  "would_merge": [int(one) for one in numbers],
                  "composed_sha": composed_sha, "composed_tree": "0" * 40,
                  "dry_run": False, "void": False}
        store.begin(record)
        return record

    def settle(self, record, state):
        """The train's own final word for the record, written as it writes it."""
        merge_train.RecordStore(self.folder_for()).complete(
            record, state=str(state), landed=False)
        return merge_train.RecordStore(self.folder_for()).all_records()[0]

    def record_state(self):
        found = merge_train.RecordStore(self.folder_for()).all_records()
        return found[0].get("state") if found else None

    def reflect(self, numbers):
        """The platform's own listing: these merges stand on the base.

        Every other request on the base is closed, so the train stage has nothing
        to compose and the tick's work is the merged-side read this node is about.
        """
        state = platform_double.load(self.host_path)
        for one in state.prs.values():
            one["state"] = "closed"
        for number, moment in numbers:
            if number == OTHER:
                state.branches["pr/%d" % OTHER] = self.heads[batch.MEMBERS[1]]
                state.next_pr = OTHER
                state.add_pr("pr/%d" % OTHER, BASE, "a newer merge", "")
            state.merge_now(int(number), merged_at=moment)
        platform_double.save(state, self.host_path)
        return state

    def seed_the_read_bound(self):
        """The hook's own starting point, as an earlier tick wrote it."""
        path = Path(self.roots.state) / "bar-drift.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        scope = train_module.records_home(self.body["bar"]["train"])
        path.write_text(json.dumps(
            {"bar": {"scopes": {scope: {"merged_from": {BASE: EARLY}}}},
             "drift": {}}, sort_keys=True), encoding="utf-8")
        return path

    def pages(self):
        """The outside-merges the owner was told, with the PR each one names."""
        return [str(one.get("body") or "") for one in self.tracker_rows()
                if str(one.get("key") or "").startswith(
                    "bvh:page:bar:outside_train_merge:")]

    def named(self):
        """The PR numbers those pages name, in the order they were written."""
        out = []
        for body in self.pages():
            head = body.split("(", 1)[-1].split(")", 1)[0].strip()
            if head:
                out.append(head)
        return out


class Withheld(unittest.TestCase):
    """Defect 1: the row the record withheld is read again once it settles."""

    def test_a_withheld_merge_is_not_passed_by_a_newer_one(self):
        world = BoundWorld()
        self.addCleanup(world.close)
        # the record: a batch of PR 1 whose merge was never decided, composed
        # from a commit that does not stand on the base
        record = world.pending_record([1], world.heads[batch.MEMBERS[1]])
        world.reflect([(1, WHEN), (OTHER, LATER)])
        world.seed_the_read_bound()
        note = world.tick_once()               # the shipped command
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.record_state(), "pending",
                         "the tick settled a record by itself: %r"
                         % (world.record_state(),))
        self.assertEqual(world.named(), [str(OTHER)],
                         "the merge the record withheld was paged while it "
                         "waited, or the newer one was not: %r"
                         % (world.pages(),))
        # the train's own reconcile settles the record: nothing stands on the base
        self.assertEqual(world.settle(record, "not_landed").get("state"),
                         "not_landed")
        note = world.tick_once()               # the next read
        self.assertEqual(note["returncode"], 0, "the second tick did not finish: "
                         "%s" % (note["stderr"][-1500:],))
        self.assertEqual(world.named(), [str(OTHER), "1"],
                         "the merge the read withheld when a newer one had moved "
                         "its bound was never told to the owner: %r"
                         % (world.pages(),))
        self.assertEqual(len(world.pages()), 2,
                         "one of the two outside merges was paged twice: %r"
                         % (world.pages(),))


if __name__ == "__main__":
    unittest.main()
