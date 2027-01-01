#!/usr/bin/env python3
"""TRK-1: a cycle is refused, and named, at the shipped readiness command.

The reviewer's row (lanes/s1/recut-rc-2.md, TRK-1#1) said the pinned fixtures
still blocked a cycle once the two refusal branches were removed: selection
excluded the members in one, and an incomplete dependency held the hanger in the
other, so only the label moved. Here every member is selected and workable and
each one's only unmet fact is the ring itself; the count is handed to
`core/readiness.py --graph`, the shipped door for a read document, and the cycle
must be the reason the board refuses it. A cycle member always has an incomplete
dependency by construction, so no fixture can make the board ready without the
branch; what the branch alone supplies is the refusal's own name.

Run: python -m unittest test_proof2_board -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

import readiness  # noqa: E402

CLI = ROOT / "core" / "readiness.py"


def read_document(*, tickets, selection, statuses):
    """The read a scan would hand the record: two agreeing reads, one page."""
    body = readiness.Read(
        kind="fixture", statuses=statuses, selection={"keys": list(selection)},
        tickets=list(tickets), board_reads=2, pages=1)
    return {
        "schema": readiness.SCHEMA, "kind": body.kind,
        "statuses": {name: list(values)
                     for name, values in body.statuses.items()},
        "selection": dict(body.selection), "tickets": list(body.tickets),
        "offboard": {}, "selected": {}, "faults": [], "pages": 1,
        "board_reads": 2, "digest": body.digest,
    }


class Cycle(unittest.TestCase):
    """TRK-1 "cycle refused", at the shipped command, with nothing else to block."""

    def graph(self, document):
        folder = Path(tempfile.mkdtemp(prefix="trk1-cycle-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, True))
        path = folder / "graph.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, "-B", str(CLI), "--graph",
                               str(path)], capture_output=True, text=True,
                              timeout=120)

    def test_a_cycle_is_refused_and_named_at_the_shipped_command(self):
        statuses = {"workable": ["CODING"], "done": ["DONE"], "held": []}
        document = read_document(
            statuses=statuses,
            selection=["A-1", "A-2", "A-3"],
            tickets=[
                {"key": "A-1", "state": "CODING", "dependencies": ["A-2"],
                 "source": "board"},
                {"key": "A-2", "state": "CODING", "dependencies": ["A-1"],
                 "source": "board"},
                {"key": "A-3", "state": "CODING", "dependencies": ["A-1"],
                 "source": "board"},
            ])
        done = self.graph(document)
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["status"], "BLOCKED")
        self.assertEqual(answer["ready"], [])
        reasons = {one["key"]: one["reason"] for one in answer["blocked"]}
        self.assertEqual(reasons, {"A-1": "cycle", "A-2": "cycle",
                                   "A-3": "cycle"},
                         "a cycle is refused by name, not as a slow ticket")
        self.assertEqual(answer["reason"], "no_ready_work")


if __name__ == "__main__":
    unittest.main()
