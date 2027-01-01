#!/usr/bin/env python3
"""TRK-1: a cycle is refused, and a 403 and a 404 block a dependent each by name.

The reviewer's two open rows (lanes/s1/recut-rc-2.md, TRK-1#1 and TRK-1#2) said
the pinned fixtures proved only the label: with the cycle branches removed the
board still blocked a cycle (its members have an incomplete dependency by
construction), and the 403/404 fixture put two blockers on one dependent, so
the second blocker held it whatever the first was called. These nodes split the
fixtures so each rule is the only thing refusing, and drive them at the shipped
door: `core/readiness.py --graph` for the cycle (a read document, the command the
record names) and `readiness.scan` over an adapter for the two protocol answers
(the function the governor's own readiness step calls).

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

import interfaces as ifc  # noqa: E402
import project_config  # noqa: E402
import readiness  # noqa: E402

CLI = ROOT / "core" / "readiness.py"


def config(keys=("A-1",)):
    """One validated project config: the statuses are the project's words."""
    return project_config.validate({
        "schema": "bvh.project-config/v1",
        "project_id": "proj-proof2",
        "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                    "statuses": {"workable": ["CODING"], "done": ["DONE"],
                                 "held": ["BLOCKED"]}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": list(keys)},
        "plan_home": {"kind": "comment"},
        "verification": {"trusted_commands": [["make"]]},
        "settings": {"release_refs": []},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
    })


def ticket(key, state="CODING", dependencies=()):
    return ifc.TicketView(key=key, state=state, revision=1,
                          dependencies=tuple(dependencies))


class Board(object):
    """The board, sliced into pages; and one-key reads that refuse or miss."""

    def __init__(self, rows=(), *, refused=None, missing=(), page_size=None):
        self.rows = list(rows)
        self.refused = dict(refused or {})
        self.missing = set(missing)
        self.page_size = page_size

    def list_ready(self, query):
        if self.refused.get("") is not None:
            raise self.refused[""]
        size = int(query.get("page_size") or self.page_size or 50)
        page = int(query.get("page") or 1)
        return self.rows[(page - 1) * size:page * size]

    def read_ticket(self, key):
        if self.refused.get(key) is not None:
            raise self.refused[key]
        if key in self.missing:
            return None
        for one in self.rows:
            if one.key == key:
                return one
        return None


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
    """TRK-1 "cycle refused", at the shipped command, with nothing else to block.

    Every member is selected and in a workable state, and each one's only
    unmet fact is the ring itself: a refusal can come from the cycle rule or
    from nowhere else. Under the rule the members and the hanger are BLOCKED
    with reason `cycle`; with the two branches removed the board still offers
    nothing (a cycle member's dependency is not complete by construction) but
    answers `blocker_not_complete`, and this node is red on the reason.
    """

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


class ProtocolAnswers(unittest.TestCase):
    """TRK-1 "403/404 = blocked not ready": each dependent has one blocker only.

    One dependent waits on a ticket the tracker forbids (a 403), another on a
    ticket it does not have (a 404), and a third on a board the tracker refuses
    to list at all. The two blockers are named apart and neither dependent is
    offered; a board read that is refused is BLOCKED, never an empty board.
    """

    def judged(self, adapter, keys=("A-1", "A-2")):
        return readiness.judge(readiness.scan(adapter, config(keys)))

    def test_a_forbidden_blocker_blocks_its_only_dependent(self):
        adapter = Board(
            [ticket("A-1", dependencies=("OLD-1",))],
            refused={"OLD-1": ifc.InterfaceRefused(
                "TrackerAdapter", "read_ticket", ifc.ADAPTER_REFUSED,
                "403 Forbidden")})
        answer = self.judged(adapter, keys=("A-1",))
        self.assertEqual(answer.status, "BLOCKED", answer.as_dict())
        rows = {one.get("key"): one for one in answer.blocked}
        self.assertEqual(rows["A-1"]["reason"], "blocker_unknown", rows["A-1"])
        self.assertEqual(rows["A-1"]["blocker"], "OLD-1", rows["A-1"])
        self.assertEqual(rows["OLD-1"]["reason"], "read_fault", rows["OLD-1"])

    def test_a_missing_blocker_blocks_its_only_dependent(self):
        adapter = Board([ticket("A-2", dependencies=("OLD-2",))],
                        missing=("OLD-2",))
        answer = self.judged(adapter, keys=("A-2",))
        self.assertEqual(answer.status, "BLOCKED", answer.as_dict())
        rows = {one.get("key"): one for one in answer.blocked}
        self.assertEqual(rows["A-2"]["reason"], "blocker_unknown", rows["A-2"])
        self.assertEqual(rows["A-2"]["blocker"], "OLD-2", rows["A-2"])
        self.assertEqual(rows["OLD-2"]["reason"], "unreadable", rows["OLD-2"])
        self.assertIn("no such ticket", str(rows["OLD-2"].get("cause")))

    def test_a_forbidden_board_is_blocked_never_an_empty_board(self):
        adapter = Board([], refused={"": ifc.InterfaceRefused(
            "TrackerAdapter", "list_ready", ifc.ADAPTER_REFUSED,
            "403 Forbidden")})
        answer = self.judged(adapter)
        self.assertEqual(answer.status, "BLOCKED", answer.as_dict())
        self.assertNotEqual(answer.status, readiness.EMPTY)
        self.assertEqual(answer.reason, "adapter_refused", answer.as_dict())


if __name__ == "__main__":
    unittest.main()
