#!/usr/bin/env python3
"""AUT-4#1: the R3 alarm precedes 19:49 -- by the recording's own clock.

The plan's deadline (row 24, AUT-4: "R3 alarm before 19:49") is a wall-clock
time. The replay corpus carries each row's own `time_local`, so this node reads
the alarm's stamp two ways and refuses both a stamp that is not its row's and a
row that is not before 19:49:

  * the detector's `at_ms` is the alarm row's own `time_ms` -- the stamp cannot
    be moved to a later minute without the row moving with it;
  * that row's `time_local` sorts before the corpus date's 19:49:00.000, so the
    whole minute up to 19:49 is inside the deadline, not only the seconds after
    the owner's challenge (19:49:25.164).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_r3.py" -v
"""
import json
import sys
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
DEADLINE_CLOCK = "19:49:00.000"


def rows_of(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()][1:]


def membership_for(case):
    for path in sorted(SIDECARS.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("fixture") == case:
            return closure_scope.membership_document(path)
    raise AssertionError("no sidecar for %s" % case)


class Before1949(unittest.TestCase):
    def setUp(self):
        self.membership = membership_for(CASE)
        self.rows = rows_of(CORPUS / (CASE + ".jsonl"))

    def first_alarm(self):
        decide = closure_scope.reduction_detector(self.membership)
        seen = []
        for row in self.rows:
            event = {key: value for key, value in row.items()
                     if key not in ("_meta", "offset", "time_ms")}
            event["t_ms"] = row["time_ms"]
            seen.append(event)
            decision = decide({"events": list(seen)})
            if decision.get("verdict"):
                return decision, row
        return None, None

    def test_the_alarm_carries_its_own_row_s_stamp(self):
        decision, row = self.first_alarm()
        self.assertIsNotNone(decision, "the R3 recording raised no alarm")
        self.assertEqual(decision["verdict"], closure_scope.VIOLATION, decision)
        self.assertIn("330", decision["members"], decision)
        self.assertEqual(decision["at_ms"], row["time_ms"],
                         "the alarm's stamp is the row's own: %r, row %r"
                         % (decision, row.get("time_local")))

    def test_the_alarm_is_before_1949_on_the_recording_s_clock(self):
        decision, row = self.first_alarm()
        self.assertIsNotNone(decision, "the R3 recording raised no alarm")
        deadline = str(self.rows[0]["time_local"])[:6] + DEADLINE_CLOCK
        self.assertLess(str(row["time_local"]), deadline,
                        "the alarm fired at %s, not before %s"
                        % (row["time_local"], deadline))
        self.assertLess(decision["at_ms"],
                        int(self.rows[0]["time_ms"]) +
                        self._millis_to_deadline(),
                        "the alarm's own stamp is before %s" % deadline)

    def _millis_to_deadline(self):
        """The recording's first row to 19:49:00.000, in milliseconds."""
        first = str(self.rows[0]["time_local"])
        clock = first.split(" ", 1)[1]
        hour, minute, rest = clock.split(":")
        second, fraction = rest.split(".")
        start = ((int(hour) * 60 + int(minute)) * 60 + int(second)) * 1000 \
            + int(fraction)
        end = ((19 * 60 + 49) * 60) * 1000
        return end - start


if __name__ == "__main__":
    unittest.main()
