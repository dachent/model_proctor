#!/usr/bin/env python3
"""A train's records belong to one repository and one base, in a folder of their own.

The clause (plan R24; the outside reader's defects 1 and 9): *a landed batch is
attributed from the train's own records* -- and a record of **another**
repository or **another** base is not this bar's to read. The reader reused a
genuine train work folder against a different bare repository with the same base
name and the governor saved a PR the base did not hold; and a record of a second
base, damaged mid-JSON, held the run's marker and paged although the base this
bar names was intact.

Both nodes run the shipped command (`gov/tick.py --config <file> --once`) over a
real bare remote, and the batch's end is the shipped train script started the way
the tick starts it (`bar/train.start_script`) on an empty queue: a run that ends
and prints its report. The records are written by the product's own store
(`core/merge_train.RecordStore`) into the folder the product's own reader names
for the body it is given (`bar/train.records_of`) -- so a fixture that is wrong
about the folder is wrong the way the product is, and never a guess of this
file's.

Run: python -m unittest test_crash_train_records -v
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

import merge_train  # noqa: E402
import train as train_module  # noqa: E402

#: The base this bar's train lands into (the batch world's own).
BASE = batch.BASE_REF
#: A second base of the same repository: another lane's integration branch.
OTHER_BASE = "integration/other"


class RecordsWorld(batch.BatchWorld):
    """The batch world with the product's own record folder in reach.

    The train block is the dry form: an empty queue composes nothing, so the run
    that ends is the shipped script's own end, and the records the reader finds
    are only the ones this fixture wrote.
    """

    def write_config(self):
        body = super().write_config()
        body["bar"]["train"]["land"] = False
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        return body

    def body_for(self, **over):
        """One train block, the way the config names it, with fields replaced."""
        return dict(self.body["bar"]["train"], **over)

    def folder_for(self, **over):
        """The folder the product's own reader names for one train block."""
        return train_module.records_of(self.body_for(**over))

    def write_record(self, folder, *, base_ref, numbers, state="landed",
                     landed=True, on_base=True, dry_run=False, void=False):
        """One batch record, written the way the train writes it."""
        store = merge_train.RecordStore(folder)
        record = {"batch": 1, "base_ref": str(base_ref),
                  "base_sha": self.base_sha, "state": "pending",
                  "merges": [{"number": int(one), "head": "0" * 40}
                             for one in numbers],
                  "would_merge": [int(one) for one in numbers],
                  "composed_sha": "0" * 40, "composed_tree": "0" * 40,
                  "dry_run": bool(dry_run), "void": bool(void)}
        store.begin(record)
        store.complete(record, state=str(state), landed=bool(landed),
                       readback={"head": self.base_sha, "tree": "0" * 40,
                                 "on_base": bool(on_base)})
        return Path(record["record_path"])

    def files_in(self, folder):
        return sorted(Path(folder).glob("batch-*.json"))

    def end_a_run(self, timeout=180):
        """The shipped starter, on an empty queue: a run that ends and prints."""
        queue = Path(self.roots.state) / "train-queue.json"
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text(json.dumps(train_module.queue_document(())),
                         encoding="utf-8")
        proc = train_module.start_script(self.body_for(), str(queue),
                                         str(self.roots.state), timeout_s=120)
        self.runs.append(proc)
        proc.wait(timeout=timeout)
        return proc


class Foreign(unittest.TestCase):
    """Defect 1: a record of another repository is never this bar's landing."""

    def test_another_repositorys_record_lands_nothing(self):
        world = RecordsWorld()
        self.addCleanup(world.close)
        ours = world.write_record(world.folder_for(), base_ref=BASE,
                                 numbers=[91])
        foreign = world.write_record(
            world.folder_for(remote=str(Path(world.tmp) / "another.git")),
            base_ref=BASE, numbers=[92])
        self.assertTrue(ours.is_file() and foreign.is_file(),
                        "the fixture wrote no record: %r" % ((ours, foreign),))
        world.end_a_run()
        note = world.tick_once()               # the shipped command
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        # the marker is consumed only by the end-of-run branch, so its absence
        # says this tick read the run that ended
        self.assertFalse((Path(world.roots.state) / "train-run.json").is_file(),
                         "the run's marker stands: the tick read no end of a run")
        self.assertEqual(world.landed(), [91],
                         "a record of another repository was read as this "
                         "base's landing: %r (the records are %r)"
                         % (world.landed(),
                            [str(one) for one in world.files_in(
                                Path(world.body["bar"]["train"]["work"])
                                / "records")]))
        self.assertEqual(world.merged(), [], "the base holds a member")
        self.assertEqual(world.base_head(), world.base_sha,
                         "the base moved under a record of another repository")


class OtherBase(unittest.TestCase):
    """Defect 9: a damaged record of another base blocks nothing here."""

    def test_a_damaged_record_of_another_base_is_not_read(self):
        world = RecordsWorld()
        self.addCleanup(world.close)
        other = world.write_record(world.folder_for(branch=OTHER_BASE),
                                   base_ref=OTHER_BASE, numbers=[93])
        # the record is cut mid-JSON, as a kill inside its own write leaves it
        other.write_bytes(other.read_bytes()[:37])
        world.end_a_run()
        note = world.tick_once()               # the shipped command
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [],
                         "a record of another base was read as this base's "
                         "landing: %r" % (world.landed(),))
        self.assertFalse((Path(world.roots.state) / "train-run.json").is_file(),
                         "the run's marker was kept for another base's record")


if __name__ == "__main__":
    unittest.main()
