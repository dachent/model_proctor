#!/usr/bin/env python3
"""Not readable is not empty: a records folder, and a marker, that cannot be read.

The clause (plan R24; the outside reader's defects 4 and 6): *a records folder
that cannot be listed is unread -- held and paged like a record that cannot be
read* -- and *a marker without the fields a run needs is unreadable: kept and
paged.* The reader denied directory enumeration in the disposable fixture and two
shipped ticks read the folder as empty: they reported idle, read the merged side
and paged the train's own merges as outside ones, with no word about the records
they never saw. And valid JSON with unusable fields bypassed the unreadable-marker
rule: an empty object was consumed (its marker removed), and an empty array raised
a bar-level adapter error and left no marker page at all.

Two nodes, one cause each. Both run the shipped command (`gov/tick.py --config
<file> --once`); the denied folder is a real deny ACE on the fixture's own records
directory, removed again when the node ends.

Run: python -m unittest test_crash_train_unread -v
"""
import json
import subprocess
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
import test_crash_governor_train as trained  # noqa: E402

import platform_double  # noqa: E402
import train as train_module  # noqa: E402

#: The base this bar's train lands into (the batch world's own).
BASE = batch.BASE_REF
#: The instant the platform states for the two merges: news, not history.
WHEN = "2026-12-27T00:00:00Z"
EARLY = "2026-12-01T00:00:00Z"
#: The deny ACE the reader used: everyone, read-data/list-directory only. The
#: principal is one spelling and the right another: icacls lifts the ACE by
#: principal alone (`/remove:d *S-1-1-0`), and by the full form it refuses 1337.
SID = "*S-1-1-0"
DENY = SID + ":(RD)"


class UnreadWorld(trained.BatchWorld):
    """The batch world whose records folder can be made unlistable."""

    def records_folder(self):
        return Path(train_module.records_of(self.body["bar"]["train"]))

    def deny_the_listing(self):
        """The folder still stats, and cannot be enumerated (a real ACE)."""
        folder = self.records_folder()
        done = subprocess.run(["icacls", str(folder), "/deny", DENY],
                              capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise AssertionError("the fixture denied nothing: %s"
                                 % ((done.stdout or "") + (done.stderr or ""),))
        try:
            list(folder.iterdir())
            raise AssertionError("the fixture did not block the listing")
        except PermissionError:
            pass
        return folder

    def allow_the_listing(self):
        """The deny is lifted, and the folder is listed again to prove it."""
        folder = self.records_folder()
        done = subprocess.run(["icacls", str(folder), "/remove:d", SID],
                              capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise AssertionError("the fixture lifted nothing: %s"
                                 % ((done.stdout or "") + (done.stderr or ""),))
        list(folder.iterdir())

    def reflect_the_merges(self):
        """The platform's own listing: both members stand merged on the base."""
        state = platform_double.load(self.host_path)
        for number in (1, 2):
            state.merge_now(number, merged_at=WHEN)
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

    def marker(self):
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


class Files(unittest.TestCase):
    """Defect 4: a records folder that cannot be listed is not an empty one."""

    def test_a_records_folder_that_cannot_be_listed_is_held_and_paged(self):
        world = UnreadWorld()
        self.addCleanup(world.close)
        world.run_train()
        self.assertEqual(world.trained([1, 2]).get("state"), "landed",
                         "the shipped train did not land the batch")
        self.assertTrue(world.marker().is_file(),
                        "the killed run left no marker to hold")
        world.reflect_the_merges()
        world.seed_the_read_bound()
        world.deny_the_listing()
        self.addCleanup(world.allow_the_listing)

        note = world.tick_once()               # the shipped command
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.pages("outside_train_merge"), [],
                         "a records folder nobody can list was read as an empty "
                         "one: the train's own merges were paged as outside "
                         "merges: %r"
                         % ([one.get("key") for one in world.pages()],))
        unread = world.pages("adapter_unknown")
        self.assertEqual(len(unread), 1,
                         "the owner was not told the records cannot be read: %r"
                         % ([one.get("key") for one in world.pages()],))
        self.assertTrue(world.marker().is_file(),
                        "the run's marker went although its records were never "
                        "read")
        second = world.tick_once()             # and the next tick says it once
        self.assertEqual(second["returncode"], 0, "the second tick did not "
                         "finish: %s" % (second["stderr"][-1500:],))
        self.assertEqual([one["id"] for one in world.pages("adapter_unknown")],
                         [one["id"] for one in unread],
                         "the next tick wrote a second page for one unread "
                         "folder")

        world.allow_the_listing()
        note = world.tick_once()               # readability returns
        self.assertEqual(note["returncode"], 0, "the third tick did not finish: "
                         "%s" % (note["stderr"][-1500:],))
        self.assertFalse(world.marker().is_file(),
                         "the marker stands after its records were read")
        self.assertEqual(world.landed(), [1, 2],
                         "the record was not read once the folder could be "
                         "listed: %r" % (world.landed(),))
        self.assertEqual(world.pages("outside_train_merge"), [],
                         "the restored read paged the train's own merges")


class MarkerShape(marker_world.MarkerWorld):
    """The marker world, for a marker whose JSON is valid and unusable."""


def check(case, text):
    """One marker's shape: kept, paged once, and never a bar-level refusal."""
    world = MarkerShape()
    case.addCleanup(world.close)
    marker = world.marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(text, encoding="utf-8")
    cut = marker.read_bytes()
    note = world.tick_once()                   # the shipped command
    case.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                     % (note["stderr"][-1500:],))
    case.assertTrue(marker.is_file(),
                    "a marker without the fields a run needs was consumed: a "
                    "second train can start beside the run it may name")
    case.assertEqual(marker.read_bytes(), cut,
                     "the marker was rewritten, so what it held is gone")
    pages = world.pages("adapter_unknown")
    case.assertEqual(len(pages), 1,
                     "the owner was not told the marker cannot be read: %r"
                     % ([one.get("key") for one in world.pages()],))
    second = world.tick_once()
    case.assertEqual(second["returncode"], 0, "the second tick did not finish: "
                     "%s" % (second["stderr"][-1500:],))
    case.assertEqual([one["id"] for one in world.pages("adapter_unknown")],
                     [one["id"] for one in pages],
                     "the next tick wrote a second page for one marker")
    case.assertTrue(marker.is_file(), "the marker was removed by a tick")


class Unusable(unittest.TestCase):
    """Defect 6: valid JSON with unusable fields is still an unreadable marker."""

    def test_a_marker_with_no_process_a_start_and_no_report_is_unreadable(self):
        check(self, json.dumps({"pid": 4242}))

    def test_a_marker_that_is_not_an_object_is_unreadable(self):
        check(self, "[]")


if __name__ == "__main__":
    unittest.main()
