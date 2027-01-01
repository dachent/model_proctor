#!/usr/bin/env python3
"""AUT-4#1: the R3 replay's recorded event time is the alarm row's own stamp.

The plan's deadline (row 24, AUT-4: "R3 alarm before 19:49") is a wall-clock
time, and the shipped replay (`core/replay_suite.py`, driven by
`closure_scope.py --r3`, the CI step of the same name) records the triggering
event's time beside the detector's verdict. Its own fixture permits
19:49:25.164 (the owner's challenge), so a recording that hard-codes 19:49:01
passes the real corpus; this node tightens the corpus's own expectation to the
alarm row's stamp plus one millisecond and runs the **shipped command** over a
copy of the corpus:

  * the alarm row is the shipped detector's answer (`reduction_detector`, the
    same call `run_r3` makes);
  * the expectation the copy carries is that row's `time_ms` + 1, so the run
    passes only when the recorded event time is that row's own -- one
    millisecond of room, not the recording's six minutes;
  * the command's answer must be `pass` for the fixture.

A replay that records a fixed later stamp (`1795312141000`) fails the tightened
deadline and the command answers `FAIL`, naming the stamp it recorded.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_r3_stamp.py" -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PKG = _HERE.parent
REPO = PKG.parents[1]
for _path in (str(REPO / "core"), str(PKG)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_scope  # noqa: E402

CORPUS = PKG / "replay_corpus" / "fixtures"
SIDECARS = PKG / "replay_corpus" / "sidecars"
CASE = "R3-list-cut"


def rows_of(path):
    return [json.loads(line) for line
            in path.read_text(encoding="utf-8-sig").splitlines()
            if line.strip()][1:]


def membership_for(case):
    for path in sorted(SIDECARS.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("fixture") == case:
            return closure_scope.membership_document(path)
    raise AssertionError("no sidecar for %s" % case)


def alarm_row(rows, membership):
    """The row the shipped detector raises on, and the detector's own answer."""
    decide = closure_scope.reduction_detector(membership)
    seen = []
    for row in rows:
        event = {key: value for key, value in row.items()
                 if key not in ("_meta", "offset", "time_ms")}
        event["t_ms"] = row["time_ms"]
        seen.append(event)
        decision = decide({"events": list(seen)})
        if decision.get("verdict"):
            return decision, row
    return None, None


class RecordedStamp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="p4-aut4-r3-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name in ("fixtures", "sidecars"):
            shutil.copytree(PKG / "replay_corpus" / name, self.tmp / name)
        self.rows = rows_of(self.tmp / "fixtures" / (CASE + ".jsonl"))
        self.membership = membership_for(CASE)
        decision, row = alarm_row(self.rows, self.membership)
        self.assertIsNotNone(decision, "the R3 recording raised no alarm")
        self.assertEqual(decision["at_ms"], row["time_ms"], decision)
        self.stamp = int(row["time_ms"])
        # the copy's own expectation: the deadline is the alarm row, +1 ms
        path = self.tmp / "fixtures" / "expectations.json"
        expectations = json.loads(path.read_text(encoding="utf-8"))
        expectations["R3"]["must_precede_time_ms"] = self.stamp + 1
        path.write_text(json.dumps(expectations, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8", newline="\n")

    def run_r3(self):
        run = subprocess.run(
            [sys.executable, str(PKG / "closure_scope.py"), "--r3",
             str(self.tmp / "fixtures"), "--sidecars", str(self.tmp / "sidecars")],
            capture_output=True, text=True, timeout=300, cwd=str(PKG),
            encoding="utf-8", errors="replace")
        answer = json.loads(run.stdout.strip().splitlines()[-1])
        return run.returncode, answer

    def test_the_replay_records_the_alarm_row_s_own_time(self):
        code, answer = self.run_r3()
        entries = {one["case"]: one for one in answer.get("entries") or ()}
        entry = entries.get(CASE) or {}
        self.assertEqual(entry.get("status"), "pass",
                         "the shipped replay did not record row %r's own time "
                         "(%d); the command answered %r"
                         % (self.stamp, self.stamp, answer))
        self.assertEqual(code, 0, answer)
        self.assertEqual(answer.get("status"), "pass", answer)


if __name__ == "__main__":
    unittest.main()
