#!/usr/bin/env python3
"""LED-4: what the train's own batch records say, after a train ends any way.

The clause (plan R24; the reader's rows 1 to 4): *a pull request the merge train
landed is recorded exactly once, and one it did not land never.* The batch world
is `test_crash_governor_batch`'s own: a bare remote, the shipped train script
started by the shipped tick's bar stage, and the governor's own row for the
numbers it kept (`bar-drift.json`'s `bar.landed`).

Four ends of a train, each a node here:

* **a dry run** (the train block's `land` is false) composes a batch and prints
  it. Nothing is on the base, so nothing is a landing;
* **a governor killed after the batch landed and before its tick read the run,
  and killed again** in the window where the run's marker is consumed: the
  numbers are the governor's to keep, and a second kill may not take them back;
* **a run whose report is empty** -- the bytes `start_script` leaves when any run
  starts (`open(report_path, "wb")`) -- is still a run whose batch landed;
* **a report from an earlier run, left standing against a later run's marker**
  lands nothing: the report is not the evidence of a landing.

The train writes one durable record per batch (`core/merge_train.RecordStore`):
begun before its merge, completed after its own read-back. That record is the
evidence these nodes read, through the shipped tick.

The train itself is run by the loop the shipped command's `--interval` makes
(a `--once` tick exits with the job that holds its child), and every read after
it is a `--once` restart: its body is printed only after its own save, so what
the state file holds when the process has ended is what that tick saved.

Run: python -m unittest test_crash_governor_train -v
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

#: The record folder the shipped command gives the train (`--work`'s `records`).
RECORDS = "records"


class BatchWorld(batch.BatchWorld):
    """The batch world, with the train's own durable records in reach."""

    def run_train(self, timeout=180):
        """The loop that runs the train, killed once the train has printed.

        The shipped train's report is the file the tick's `start_script` opens:
        empty from the start, written at the end. The loop's interval is the
        batch world's 60s, so the kill lands long before its second tick.
        """
        proc = self.start(once=False)
        if not kit.wait_for(lambda: self.report() is not None, timeout=timeout,
                            interval=0.2):
            note = self.finish(proc, timeout=60)
            raise AssertionError("the shipped train printed no report: %s"
                                 % (note["stderr"][-1200:],))
        killed = self.kill(proc)
        if killed["returncode"] == 0:
            raise AssertionError("the governor was not killed: %s" % (killed,))
        return killed

    def records(self):
        """The train's own durable records, as the folder holds them.

        The folder is the product's own per-repository, per-base folder under the
        work folder (`bar/train.records_of`), so the glob is one level down as
        well as at the top; nothing of what a record says is changed here.
        """
        folder = Path(self.body["bar"]["train"]["work"]) / RECORDS
        paths = sorted(folder.glob("batch-*.json")) + sorted(
            folder.glob("*/batch-*.json"))
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in paths]

    def report_path(self):
        """The report file the marker names: the run's own, never a fixed name."""
        try:
            body = json.loads((Path(self.roots.state) / "train-run.json")
                              .read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        path = str(body.get("report") or "")
        return Path(path) if path else None

    def loss_report(self):
        """The bytes `start_script` leaves at the start of a run: nothing."""
        path = self.report_path()
        if path is None:
            raise AssertionError("the run's marker names no report")
        path.write_bytes(b"")
        return path

    def trained(self, numbers):
        """Wait for the record of a batch whose members are `numbers`."""
        def there():
            for record in self.records():
                names = [one.get("number") for one in record.get("merges") or ()]
                if names == list(numbers):
                    return record
            return None
        kit.wait_for(lambda: there() is not None, timeout=180, interval=0.2)
        return there()


class DryRun(BatchWorld):
    """The batch world with the train in its dry-run form."""

    def write_config(self):
        body = super().write_config()
        body["bar"]["train"]["land"] = False
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        return body


#: The launcher: the kit's own first act (its pid into the file the kill names),
#: then the train's marker removal held open -- the window a kill is aimed at --
#: then the tick's own main. Nothing of the write's sequence is played here.
PAUSED = '''"""the launcher: its pid, the marker removal held open, then the tick."""
import os
import sys
import time
sys.path[:0] = %(paths)r
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
import bar_hook                     # the bar's own folder, on sys.path
import train
_orig = train._drop


def _drop(path):
    _orig(path)
    with open(%(held)r, "w", encoding="utf-8") as handle:
        handle.write(str(path))
    time.sleep(%(seconds)r)


train._drop = _drop
import tick
raise SystemExit(tick.main(sys.argv[2:]))
'''


class SecondKill(BatchWorld):
    """The batch world whose next tick is killed in its marker's own window."""

    def pause_after_the_marker(self, seconds=60.0):
        self.held = Path(self.tmp) / "marker-removed"
        self.launcher.write_text(PAUSED % {"paths": kit.PATHS,
                                           "held": str(self.held),
                                           "seconds": float(seconds)},
                                 encoding="utf-8")

    def marker(self):
        return Path(self.roots.state) / "train-run.json"


class Refused(BatchWorld):
    """The batch world whose train refuses at once: another process holds the lease."""

    def hold_the_lease(self):
        import merge_train
        lease = Path(self.body["bar"]["train"]["lease"])
        lease.parent.mkdir(parents=True, exist_ok=True)
        # the holder is this process, alive, in the train's own spelling of a
        # creation time: the lease's dead-holder reclaim must not take it
        lease.write_text(json.dumps({
            "owner": "the crash fixture's own process", "pid": os.getpid(),
            "pid_created": merge_train._pid_created(os.getpid()),
            "created": 1.0}), encoding="utf-8")
        return lease


class Dry(unittest.TestCase):
    """Point 1: a successful dry run is not a landing."""

    def test_a_dry_run_records_no_landing(self):
        world = DryRun()
        self.addCleanup(world.close)
        world.run_train()
        report = world.report()
        self.assertTrue(report.get("dry_run"), "the run is not a dry run: %r"
                        % (report.get("dry_run"),))
        numbers = [one.get("number") for one in
                   ((report.get("batches") or [{}])[0].get("merges") or ())]
        self.assertEqual(numbers, [1, 2],
                         "the dry run composed no batch: %r"
                         % (report.get("batches"),))
        note = world.tick_once()               # the restart, the shipped command
        self.assertEqual(note["returncode"], 0, "the restart did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [],
                         "a dry run was recorded as a landing: %r"
                         % (world.landed(),))
        self.assertEqual(world.base_head(), world.base_sha,
                         "the dry run moved the base")
        self.assertEqual(world.merged(), [], "the dry run merged a member")


class KilledAgain(unittest.TestCase):
    """Point 2: a second kill does not lose a batch that landed."""

    def test_a_batch_that_landed_survives_a_second_kill(self):
        world = SecondKill()
        self.addCleanup(world.close)
        world.run_train()
        record = world.trained([1, 2])
        self.assertIsNotNone(record, "the train wrote no landed record")
        self.assertEqual(record.get("state"), "landed", record)
        self.assertEqual(world.merged(), [1, 2],
                         "the batch did not stand on the base at the kill")
        self.assertIn(world.landed(), (None, []),
                      "the row was written before the second run: %r"
                      % (world.landed(),))
        base_at_kill = world.base_head()

        world.pause_after_the_marker()         # the window: the marker is gone
        proc = world.start(once=True)
        self.assertTrue(kit.wait_for(lambda: not world.marker().is_file(),
                                     timeout=180, interval=0.05),
                        "the tick never consumed the run's marker")
        killed = world.kill(proc)
        self.assertNotEqual(killed["returncode"], 0,
                            "the second tick was not killed: %s" % (killed,))
        note = world.tick_once()               # a third tick, on the same state
        self.assertEqual(note["returncode"], 0, "the third tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [1, 2],
                         "a second kill took the landed batch back: %r"
                         % (world.landed(),))
        self.assertEqual(world.merged(), [1, 2],
                         "the restart merged something else")
        self.assertEqual(world.base_head(), base_at_kill,
                         "the restart moved the base again")


class NoReport(unittest.TestCase):
    """Point 3: a run that printed no report is still read from its record."""

    def test_a_batch_that_landed_is_recorded_without_a_report(self):
        world = BatchWorld()
        self.addCleanup(world.close)
        world.run_train()
        record = world.trained([1, 2])
        self.assertIsNotNone(record, "the train wrote no landed record")
        self.assertEqual(world.merged(), [1, 2],
                         "the batch did not stand on the base at the kill")
        # the bytes `start_script` leaves at the start of every run
        report = world.loss_report()
        self.assertEqual(report.read_bytes(), b"", "the report stands")
        note = world.tick_once()               # the restart, the shipped command
        self.assertEqual(note["returncode"], 0, "the restart did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [1, 2],
                         "a run with no report lost the batch it landed: %r"
                         % (world.landed(),))
        self.assertEqual(world.merged(), [1, 2],
                         "the restart merged something else")


class EarlierReport(unittest.TestCase):
    """Point 4: a report from an earlier run lands nothing."""

    def test_an_earlier_runs_report_lands_nothing(self):
        world = DryRun()
        self.addCleanup(world.close)
        world.run_train()
        earlier_path = world.report_path()
        self.assertIsNotNone(earlier_path, "the dry run's marker names no report")
        earlier = earlier_path.read_bytes()
        self.assertTrue(earlier, "the dry run printed no report")
        # a later run, started by the shipped starter: it opens the report for
        # truncation and names itself in the marker; it is killed before it prints
        import train as train_module
        queue = Path(world.roots.state) / "train-queue.json"
        self.assertTrue(queue.is_file(), "the tick wrote no queue for the train")
        later = train_module.start_script(world.body["bar"]["train"], str(queue),
                                          world.roots.state, timeout_s=300)
        later.kill()
        later.wait(timeout=60)
        report = world.report_path()
        self.assertEqual(report.read_bytes(), b"",
                         "the later run wrote a report")
        earlier_path.write_bytes(earlier)      # the earlier run's bytes, restored
        note = world.tick_once()               # the restart, the shipped command
        self.assertEqual(note["returncode"], 0, "the restart did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [],
                         "an earlier run's report landed a batch: %r"
                         % (world.landed(),))
        self.assertEqual(world.base_head(), world.base_sha,
                         "the base moved under a report that names nothing")
        self.assertEqual(world.merged(), [], "the base holds a member")


class FailedPage(unittest.TestCase):
    """Point 5: a train that failed is heard by the owner."""

    def test_a_failed_train_reaches_the_owner(self):
        world = Refused()
        self.addCleanup(world.close)
        world.hold_the_lease()
        world.run_train()
        report = world.report()
        self.assertTrue(report.get("refused"),
                        "the train did not refuse on the held lease: %r"
                        % (report.get("refused"),))
        note = world.tick_once()               # the restart, the shipped command
        self.assertEqual(note["returncode"], 0, "the restart did not finish: %s"
                         % (note["stderr"][-1500:],))
        rows = world.rows("SELECT entity_id, payload FROM events "
                          "WHERE kind='page' AND entity_id LIKE '%train_%'")
        self.assertEqual(len(rows), 1,
                         "the owner was not told the train failed: %r"
                         % (rows,))
        key = str(rows[0]["entity_id"])
        self.assertTrue(key.startswith("bvh:page:bar:train_failed:"),
                        "the page is keyed %r" % (key,))
        written = [row for row in world.tracker_rows() if row.get("key") == key]
        self.assertEqual(len(written), 1,
                         "the page is not one object on the far side: %r"
                         % (written,))


if __name__ == "__main__":
    unittest.main()
