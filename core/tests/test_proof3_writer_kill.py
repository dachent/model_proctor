#!/usr/bin/env python3
"""LED-2#5 and LED-2#1: a governor killed after each kind of remote write.

The clause (plan line 131/664): the governor is killed after each kind of remote
write and before its result row; after the restart one remote object and one
completed row exist, and a landed batch is attributed. The reader's objection
was that the all-kind node simulated the kill in process and the real process
killed at five points wrote comments only.

Here the write is made by a **child process** for every kind of
`remote_writes.KIND_TABLE`, which dies with `os._exit(9)` after the platform has
the object and before the writer reads its answer. The child pickles the
platform double's state as it stands, so the restart sees exactly the object the
dead governor left. The parent then runs the shipped reconcile — the function
`gov/wiring.settle_writes` calls — on the same store and double, and asserts one
object, one CONFIRMED row and no second write. The `pr_merge` case asserts the
row and the object name the pull request the batch merged (its attribution).

Run: python -m unittest discover -s core/tests -p "test_proof3_writer_kill.py" -v
"""
import json
import os
import pickle
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests"))

import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402
import test_remote_writes as trw  # noqa: E402

CHILD = r'''
import os, pickle, sys
root, folder, kind, key = sys.argv[1:5]
sys.path[:0] = [root + "/core", root + "/core/tests"]
import test_remote_writes as trw
case = trw.Project(folder)
adapter, target, body, options, call, double = trw.kind_case(kind, case, key)
def killing(gated, intent_key):
    """The kind's own write, then death: send is the production caller."""
    result = call(gated, intent_key)
    with open(os.path.join(folder, "double.pickle"), "wb") as handle:
        pickle.dump(double, handle)
    os._exit(9)
# the shipped `send` (begin, claim, the adapter call at `remote_writes.py:1910`)
# makes the write; the death is inside the call, before the answer is read
case.writer.send(adapter, killing, kind=kind, target=target, body=body,
                 key=key, **options)
raise SystemExit(3)
'''


class EveryKind(unittest.TestCase):
    PAYLOAD = ("the platform's answer was never read: the governor died after "
               "the write")

    def one(self, kind):
        folder = Path(tempfile.mkdtemp(dir=self.tmp, prefix="kill-" + kind + "-"))
        self.addCleanup(trw.shutil.rmtree, str(folder), True)
        key = ("bvh:bar-approve:findings:proof3" if kind == "status_write"
               else "bvh:proof3-" + kind)
        child = subprocess.run(
            [sys.executable, "-B", "-c", CHILD, str(ROOT), str(folder), kind,
             key], capture_output=True, text=True, timeout=300)
        self.assertEqual(child.returncode, 9, (kind, child.stderr[-800:]))
        db = folder / "control.db"
        with open(str(folder / "double.pickle"), "rb") as handle:
            double = pickle.load(handle)
        self.assertEqual(trw.objects_under(double, key), 1,
                         (kind, "the dead governor left no object"))
        before = trw.all_objects(double)

        conn = state_schema.open_control(db, create=False)
        self.addCleanup(conn.close)
        gate = outbound_gate.OutboundGate(conn=conn, lane=trw.LANE,
                                          policy=trw.POLICY)
        # the side the product's own rule names (`side_of`), the same grouping
        # `gov/wiring.settle_writes` uses to pick the adapter
        adapter = (gate.gated_code_host(double)
                   if remote_writes.side_of(key, kind) == "code_host"
                   else gate.gated_tracker(double))
        clock = trw.Clock(time.time() + 1000)
        leases = leases_module.LeaseStore(
            db, clock=lambda: remote_writes._iso(clock.now))
        self.addCleanup(leases.close)
        writer = remote_writes.RemoteWriter(
            db, lane=trw.LANE, policy=trw.POLICY, repo=trw.REPO,
            settle_seconds=30, clock=clock, sleep=lambda seconds: None,
            lease_store=leases)
        self.addCleanup(writer.close)
        outcomes = writer.reconcile(adapter)
        self.assertEqual(len(outcomes), 1, (kind, outcomes))
        outcome = outcomes[0]
        self.assertEqual(outcome.intent.state, "CONFIRMED", (kind, outcome.why))
        self.assertEqual(outcome.result.outcome, "LANDED", (kind, outcome.why))
        self.assertEqual(trw.all_objects(double), before,
                         (kind, "the restart sent the write again"))
        self.assertEqual(trw.objects_under(double, key), 1, kind)
        intents = writer.intents()
        self.assertEqual(len(intents), 1, (kind, intents))
        if kind == "pr_merge":
            # the landed batch is attributed: the completed row and the object
            # name the pull request the batch merged
            number = int(intents[0].target)
            self.assertEqual(outcome.result.remote_id, str(number), kind)
        return outcome

    def test_every_kind_killed_after_its_write_leaves_one_object_and_one_row(self):
        for kind in sorted(remote_writes.KIND_TABLE):
            with self.subTest(kind=kind):
                self.one(kind)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-kill-"))
        self.addCleanup(trw.shutil.rmtree, str(self.tmp), True)


if __name__ == "__main__":
    unittest.main()
