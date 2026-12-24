#!/usr/bin/env python3
"""TRK-1: the board, what may start, and what waits for what.

What this suite pins (plan line 186, TRK-1; 5.1 R043), to the lead's ruling of
2026-12-24 and the first review's scenes:

  * the adapter offers the board and readiness judges it: a ticket whose blocker
    is still open is not ready, one whose state cannot begin is not ready, and
    each is in `blocked` with its reason and its blocker named;
  * a blocker on no page is read with `read_ticket`; one that cannot be read
    leaves its dependent `blocker_unknown`; done on the tracker but not landed in
    our ledger is `not_landed`;
  * a cycle blocks its members and everything hanging on them, the rest of the
    board stays ready, one event records it all — no refusal;
  * the read happens outside every transaction: the command carries the finished
    read, the harness re-derives its digest, and two processes scanning at once
    do not meet each other's lock;
  * any fault of the read is BLOCKED with its page and reason, recorded;
  * keys are compared exactly: a ticket whose links are unusable is `unreadable`,
    one whose own key is unusable stops the scan;
  * the CLI exits 0 for READY or an honest empty board, 3 for BLOCKED, 2 for a
    refused input, and never prints a traceback.

Every database and spool is under a temporary directory; the environment and the
working directory are left as the module found them.

Run: python -m unittest discover -s core/tests -v
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import readiness  # noqa: E402
import state_commands  # noqa: E402

CLI = ROOT / "core" / "readiness.py"

_MODULE_ENV = {}


def setUpModule():
    _MODULE_ENV.clear()
    _MODULE_ENV.update(os.environ)
    _MODULE_ENV["cwd"] = os.getcwd()


def tearDownModule():
    changed = sorted(key for key in set(_MODULE_ENV) | set(os.environ)
                     if key != "cwd" and _MODULE_ENV.get(key) != os.environ.get(key))
    left = [] if os.getcwd() == _MODULE_ENV["cwd"] else ["cwd"]
    if changed or left:
        raise AssertionError("the module left its environment changed: %s"
                             % sorted(changed + left))


def ticket(key, state="CODING", dependencies=()):
    return ifc.TicketView(key=key, state=state, revision=1,
                          dependencies=tuple(dependencies))


class FakeTracker(object):
    """The board, a fault, a board that moves, and read_ticket for blockers."""

    def __init__(self, tickets=(), *, page_size=2, cap=None, ignore_paging=False,
                 script=None, fault_page=None, fault=None, moving=False,
                 offboard=None, junk=False, slow=0.0):
        self.tickets = list(tickets)
        self.page_size = page_size
        self.cap = cap
        self.ignore_paging = ignore_paging
        self.script = script
        self.fault_page = fault_page
        self.fault = fault
        self.moving = moving
        self.offboard = dict(offboard or {})
        self.junk = junk
        self.slow = slow
        self.calls = []
        self.boards = 0

    def list_ready(self, query):
        import time
        self.calls.append(dict(query))
        if self.slow:
            time.sleep(self.slow)
        number = int(query.get("page", 1))
        if self.fault_page is not None and number == self.fault_page and \
                self.fault is not None:
            raise self.fault
        if self.junk:
            return self.junk if not isinstance(self.junk, bool) else [42]
        board = list(self.tickets)
        if self.moving:
            if number == 1:
                self.boards += 1
            if self.boards % 2 == 0:
                board = board + [ticket("DEMO-9")]
        if self.script is not None:
            return list(self.script[number - 1]) if number <= len(self.script) \
                else []
        if self.ignore_paging:
            return board
        size = int(query.get("page_size", self.page_size))
        if self.cap is not None:
            size = min(size, self.cap)
        start = (number - 1) * size
        return board[start:start + size]

    def read_ticket(self, key):
        if key not in self.offboard:
            return None
        value = self.offboard[key]
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, dict):
            return ticket(key, **value)
        return ticket(key, state=value)


JUDGE_ONLY = ("done_states", "not_workable", "work_states", "ledger_states",
              "blocks_link")


class _Base(unittest.TestCase):
    def judge(self, **kwargs):
        extra = {name: kwargs.pop(name) for name in JUDGE_ONLY if name in kwargs}
        return readiness.judge(readiness.Read(**kwargs), **extra)


class Board(_Base):
    def test_a_ticket_behind_an_open_blocker_is_not_ready(self):
        # the first review's scene: A-1 CODING, A-2 depends on A-1
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": []},
            {"key": "A-2", "state": "CODING", "dependencies": ["A-1"]}])
        self.assertEqual(answer.status, "READY")
        self.assertEqual(answer.keys(), ["A-1"])
        self.assertEqual([(one["key"], one["reason"], one["blocker"])
                          for one in answer.blocked],
                         [("A-2", "blocker_not_complete", "A-1")])

    def test_a_state_that_cannot_begin_is_not_ready(self):
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "BLOCKED", "dependencies": []},
            {"key": "A-2", "state": "DONE", "dependencies": []},
            {"key": "A-3", "state": "CODING", "dependencies": []}])
        self.assertEqual(answer.keys(), ["A-3"])
        self.assertEqual([(one["key"], one["reason"]) for one in answer.blocked],
                         [("A-1", "state_not_workable"),
                          ("A-2", "state_not_workable")])

    def test_a_named_work_state_vocabulary_is_honoured(self):
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "To Do", "dependencies": []},
            {"key": "A-2", "state": "CODING", "dependencies": []}],
            work_states=("CODING",))
        self.assertEqual(answer.keys(), ["A-2"])
        self.assertEqual(answer.blocked[0]["reason"], "state_not_workable")

    def test_a_blocker_off_the_board_is_read_with_read_ticket(self):
        answer = readiness.judge(readiness.scan(
            FakeTracker([ticket("A-1", dependencies=["OLD-1"])],
                        offboard={"OLD-1": "DONE"})))
        self.assertEqual(answer.status, "READY")
        self.assertEqual(answer.keys(), ["A-1"])

    def test_an_unreadable_blocker_blocks_its_dependent(self):
        answer = readiness.judge(readiness.scan(
            FakeTracker([ticket("A-1", dependencies=["OLD-1"])],
                        offboard={})))
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "no_ready_work")
        self.assertEqual(answer.blocked[0]["reason"], "blocker_unknown")
        self.assertEqual(answer.blocked[0]["blocker"], "OLD-1")

    def test_a_blocker_read_that_raises_is_blocker_unknown(self):
        answer = readiness.judge(readiness.scan(
            FakeTracker([ticket("A-1", dependencies=["OLD-1"])],
                        offboard={"OLD-1": TimeoutError("slow")})))
        self.assertEqual(answer.blocked[0]["reason"], "blocker_unknown")

    def test_a_blocker_done_but_not_landed_blocks(self):
        read = readiness.Read(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": ["OLD-1"]}],
            offboard={"OLD-1": {"read": True, "state": "DONE"}})
        answer = readiness.judge(read, ledger_states={"OLD-1": "CODING"})
        self.assertEqual(answer.blocked[0]["reason"], "not_landed")
        self.assertEqual(answer.blocked[0]["blocker"], "OLD-1")
        landed = readiness.judge(read, ledger_states={"OLD-1": "DONE"})
        self.assertEqual(landed.keys(), ["A-1"])

    def test_the_order_puts_a_blocker_before_its_dependent(self):
        # B-1 blocks two others; B-2 and B-3 are free
        answer = self.judge(tickets=[
            {"key": "B-2", "state": "CODING", "dependencies": []},
            {"key": "B-1", "state": "CODING", "dependencies": []},
            {"key": "B-3", "state": "CODING", "dependencies": []},
            {"key": "B-4", "state": "CODING", "dependencies": ["B-1"]}])
        self.assertEqual(answer.keys()[0], "B-1")

    def test_an_honest_empty_board_is_empty(self):
        answer = self.judge(tickets=[])
        self.assertEqual(answer.status, "EMPTY")
        self.assertEqual(answer.reason, "empty_board")
        self.assertTrue(answer.ok)


class Shape(_Base):
    def test_unusable_links_make_that_ticket_unreadable(self):
        read = readiness.Read(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-2", "state": "CODING", "dependencies": [],
             "reason": "unreadable"}])
        answer = readiness.judge(read)
        reasons = {one["key"]: (one["reason"], one["blocker"])
                   for one in answer.blocked}
        self.assertEqual(reasons["A-2"], ("unreadable", None))
        # its dependent cannot know whether the blocker is complete
        self.assertEqual(reasons["A-1"], ("blocker_unknown", "A-2"))
        self.assertEqual(answer.keys(), [])

    def test_an_unusable_key_stops_the_whole_scan(self):
        read = readiness.Read(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": []},
            {"key": "not a key", "reason": "unusable_key"}])
        answer = readiness.judge(read)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "unusable_key")
        self.assertEqual(answer.keys(), [])

    def test_a_lowercase_or_spaced_key_is_a_wrong_shape(self):
        for key in ("a-1", "A-1 ", " A-1", "A-1x", ""):
            with self.subTest(key=key):
                adapter = FakeTracker([ticket(key)])
                read = readiness.scan(adapter)
                self.assertTrue(read.faults, key)
                self.assertEqual(read.faults[0]["reason"], "unusable_key", key)

    def test_a_null_dependency_list_is_unreadable_not_a_crash(self):
        broken = ticket("A-1")
        object.__setattr__(broken, "dependencies", None)
        read = readiness.scan(FakeTracker([broken]))
        self.assertFalse(read.faults)
        answer = readiness.judge(read)
        self.assertEqual(answer.blocked[0]["reason"], "unreadable")

    def test_a_text_dependency_list_is_unreadable_not_read_letter_by_letter(self):
        broken = ticket("A-1")
        object.__setattr__(broken, "dependencies", "A-2")
        read = readiness.scan(FakeTracker([broken]))
        self.assertFalse(read.faults)
        answer = readiness.judge(read)
        self.assertEqual(answer.blocked[0]["reason"], "unreadable")
        self.assertEqual(answer.blocked[0]["key"], "A-1")


class Cycle(_Base):
    def test_a_cycle_blocks_its_members_and_the_rest_stays_ready(self):
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-2", "state": "CODING", "dependencies": ["A-1"]},
            {"key": "A-3", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-4", "state": "CODING", "dependencies": []}])
        self.assertEqual(answer.status, "READY")
        self.assertEqual(answer.keys(), ["A-4"])
        reasons = {one["key"]: one["reason"] for one in answer.blocked}
        self.assertEqual(reasons, {"A-1": "cycle", "A-2": "cycle",
                                   "A-3": "cycle"})

    def test_the_cycle_is_named_for_each_of_its_members(self):
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-2", "state": "CODING", "dependencies": ["A-1"]}])
        named = {one["key"]: one["cycle"] for one in answer.blocked}
        self.assertEqual(named["A-1"], "A-1 -> A-2 -> A-1")
        self.assertEqual(named["A-2"], "A-1 -> A-2 -> A-1")

    def test_a_self_dependency_is_a_cycle_of_one(self):
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": ["A-1"]}])
        self.assertEqual(answer.blocked[0]["reason"], "cycle")

    def test_both_directions_between_one_pair_are_a_cycle_of_two(self):
        # A24: the outward link says "the linked key waits for me"; one entry
        # each way is one cycle, whichever name the project uses
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-2", "state": "CODING", "dependencies": ["A-1"]}],
            blocks_link="blocks")
        self.assertEqual([one["reason"] for one in answer.blocked],
                         ["cycle", "cycle"])


class Direction(_Base):
    def test_the_outward_link_inverts(self):
        # with "blocks": A-1 blocks A-2, so A-2 waits for A-1
        answer = self.judge(tickets=[
            {"key": "A-1", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-2", "state": "CODING", "dependencies": []}],
            blocks_link="blocks")
        self.assertEqual(answer.keys(), ["A-1"])
        self.assertEqual([(one["key"], one["blocker"])
                          for one in answer.blocked], [("A-2", "A-1")])

    def test_an_unknown_link_name_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            readiness.scan(FakeTracker([]), blocks_link="is bloked by")
        self.assertEqual(ctx.exception.code, ifc.ARGUMENT_MISSING)


class Scan(_Base):
    def test_every_page_is_read_and_two_reads_agree(self):
        adapter = FakeTracker([ticket("DEMO-%d" % n) for n in (3, 1, 2)],
                              cap=2)
        read = readiness.scan(adapter, page_size=10)
        self.assertFalse(read.faults)
        self.assertEqual(len(read.tickets), 3)
        self.assertEqual(read.pages, 2)
        self.assertEqual(read.board_reads, 2)
        self.assertEqual([call["page"] for call in adapter.calls][:3], [1, 2, 3])

    def test_a_repeated_page_is_a_fault(self):
        adapter = FakeTracker([ticket("DEMO-1"), ticket("DEMO-2")],
                              ignore_paging=True)
        read = readiness.scan(adapter, page_size=1)
        self.assertEqual(read.faults[0]["reason"], "pagination_unverified")

    def test_a_transient_fault_is_blocked_with_its_page(self):
        for fault in (TimeoutError("slow"), ConnectionResetError("reset"),
                      ValueError("odd")):
            with self.subTest(fault=type(fault).__name__):
                read = readiness.scan(FakeTracker([ticket("DEMO-1")],
                                                  page_size=1, fault_page=1,
                                                  fault=fault))
                self.assertEqual(read.faults[0]["reason"], "read_fault")
                self.assertEqual(read.faults[0]["page"], 1)
                answer = readiness.judge(read)
                self.assertEqual(answer.status, "BLOCKED")
                self.assertEqual(answer.reason, "read_fault")

    def test_a_403_is_blocked_with_its_page(self):
        read = readiness.scan(FakeTracker(
            [ticket("DEMO-1")], page_size=1, fault_page=1,
            fault=ifc.InterfaceRefused("FakeTracker", "list_ready",
                                       ifc.ADAPTER_UNKNOWN, "403")))
        self.assertEqual(read.faults[0]["reason"], "adapter_unknown")
        self.assertEqual(read.faults[0]["page"], 1)

    def test_a_board_that_will_not_settle_is_blocked(self):
        read = readiness.scan(FakeTracker([ticket("DEMO-1")], moving=True),
                              reads=3)
        self.assertEqual(read.faults[0]["reason"], "board_moving")
        answer = readiness.judge(read)
        self.assertEqual(answer.status, "BLOCKED")

    def test_an_answer_that_is_not_a_page_is_a_fault(self):
        read = readiness.scan(FakeTracker([ticket("DEMO-1")], junk=True))
        self.assertEqual(read.faults[0]["reason"], "answer_not_a_page")

    def test_the_scan_is_the_same_twice(self):
        def read():
            return readiness.scan(FakeTracker([ticket("DEMO-1"),
                                               ticket("DEMO-2")]), page_size=1)
        self.assertEqual(read().digest, read().digest)

    def test_the_digest_moves_with_the_board(self):
        one = readiness.scan(FakeTracker([ticket("DEMO-1")]))
        two = readiness.scan(FakeTracker([ticket("DEMO-1", state="VERIFY")]))
        self.assertNotEqual(one.digest, two.digest)


class _Store(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="rd-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.db = self.root / "control.db"
        self.spool = self.root / "spool"
        self.state = self.root / "state"
        self.spool.mkdir()
        self.state.mkdir()
        ledger_module.Ledger.create(self.db).close()
        self.read = readiness.scan(FakeTracker([ticket("A-1"),
                                                ticket("A-2", dependencies=["A-1"])]),
                                   page_size=10).as_dict()

    def commands(self):
        handlers = readiness.ReadinessHandlers()
        commands = state_commands.StateCommands(self.db, self.spool, self.state,
                                                handlers=handlers.mapping())
        self.addCleanup(commands.close)
        return commands

    def request(self, payload=None, rid="00000000000000000001-r001"):
        body = {"project_id": "proj-fixture", "read": self.read}
        body.update(payload or {})
        return ifc.StateRequest(request_id=rid, sid="sid-pln",
                                verb="readiness_scan", register_revision=0,
                                payload=body, requested_at="2026-12-24T00:00:00")

    def events(self, entity_id="proj-fixture"):
        return ledger_module.Ledger.open(self.db).events("readiness", entity_id)


class Record(_Store):
    def test_the_command_carries_the_read_and_one_event_records_it(self):
        answer = self.commands().apply(self.request())
        self.assertTrue(answer.ok, answer)
        self.assertEqual(answer.payload["status"], "READY")
        self.assertEqual([one["key"] for one in answer.payload["ready"]], ["A-1"])
        self.assertEqual(answer.payload["blocked"][0]["blocker"], "A-1")
        rows = self.events()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].kind, "decision")
        self.assertEqual(rows[0].payload["digest"], self.read["digest"])

    def test_a_read_that_does_not_match_its_digest_is_refused(self):
        command = self.commands()
        altered = dict(self.read)
        altered["tickets"] = list(altered["tickets"]) + [
            {"key": "A-9", "state": "CODING", "dependencies": []}]
        answer = command.apply(self.request({"read": altered,
                                             "digest": self.read["digest"]}))
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.events(), [])

    def test_a_scan_without_a_project_is_refused(self):
        answer = self.commands().apply(self.request({"project_id": None}))
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.events("anything"), [])

    def test_the_same_request_twice_is_one_event(self):
        commands = self.commands()
        first = commands.apply(self.request())
        again = commands.apply(self.request())
        self.assertTrue(first.ok and again.ok, (first, again))
        self.assertEqual(first.payload["ready"], again.payload["ready"])
        self.assertEqual(len(self.events()), 1)

    def test_a_restart_still_answers_and_adds_no_event(self):
        commands = self.commands()
        self.assertTrue(commands.apply(self.request()).ok)
        commands.close()
        second = self.commands()
        answer = second.apply(self.request())
        self.assertTrue(answer.ok, answer)
        self.assertEqual(len(self.events()), 1)

    def test_a_new_request_after_a_restart_is_the_next_revision(self):
        commands = self.commands()
        self.assertTrue(commands.apply(self.request()).ok)
        commands.close()
        second = self.commands()
        self.assertTrue(second.apply(self.request(
            rid="00000000000000000002-r002")).ok)
        self.assertEqual([row.revision_after for row in self.events()], [1, 2])

    def test_the_default_clock_writes_a_real_timestamp(self):
        self.assertTrue(self.commands().apply(self.request()).ok)
        at = self.events()[0].at
        parsed = datetime.datetime.strptime(at, "%Y-%m-%dT%H:%M:%S")
        self.assertEqual(parsed.year, datetime.datetime.now().year)

    def test_a_wrong_shaped_payload_is_a_refused_answer(self):
        commands = self.commands()
        for payload in ({"read": "board"}, {"read": {"tickets": "no"}},
                        {"read": dict(self.read, blocks_link="depends on")}):
            with self.subTest(payload=str(payload)[:40]):
                answer = commands.apply(self.request(payload,
                                                     rid="0000000000000000000%d-x"
                                                     % len(str(payload))))
                self.assertFalse(answer.ok, answer)
                self.assertIn(answer.code, (ifc.REQUEST_INVALID,
                                            ifc.SCHEMA_REFUSED))

    def test_the_ledger_state_of_a_blocker_is_read_inside_the_unit(self):
        # the read's only blocker is off the board; the ledger has it in CODING,
        # so the tracker's DONE is not landed
        self.read = readiness.scan(FakeTracker(
            [ticket("A-1", dependencies=["OLD-1"])],
            offboard={"OLD-1": "DONE"})).as_dict()
        conn = ledger_module.Ledger.open(self.db).connection()
        conn.execute("INSERT INTO tickets(key, title, state, revision, "
                     "opened_at, updated_at) VALUES('OLD-1', 'a ticket', "
                     "'CODING', 0, '2026-12-24', '2026-12-24')")
        conn.commit()
        answer = self.commands().apply(self.request())
        self.assertTrue(answer.ok, answer)
        self.assertEqual(answer.payload["blocked"][0]["reason"], "not_landed")


SCAN_TOOL = '''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import ledger as ledger_module
import readiness, state_commands

class Slow:
    def list_ready(self, query):
        time.sleep(0.4)
        page = int(query.get("page", 1))
        size = int(query.get("page_size", 2))
        board = [ifc.TicketView(key="A-1", state="CODING", revision=1),
                 ifc.TicketView(key="A-2", state="CODING", revision=1,
                                dependencies=("A-1",))]
        start = (page - 1) * size
        return board[start:start + size]
    def read_ticket(self, key):
        raise ifc.InterfaceRefused("Slow", "read_ticket", ifc.ADAPTER_UNKNOWN,
                                   "no such ticket")

read = readiness.scan(Slow(), page_size=2)
commands = state_commands.StateCommands(sys.argv[2], sys.argv[3], sys.argv[4],
                                        handlers=readiness.ReadinessHandlers().mapping())
request = ifc.StateRequest(request_id=sys.argv[5], sid="sid-pln",
                           verb="readiness_scan", register_revision=0,
                           payload={"project_id": "proj-fixture",
                                    "read": read.as_dict()},
                           requested_at="2026-12-24T00:00:00")
answer = commands.apply(request)
commands.close()
print(json.dumps({"ok": answer.ok, "code": answer.code,
                  "status": (answer.payload or {}).get("status")}))
'''


class Concurrency(_Store):
    def test_two_processes_scan_and_record_at_once(self):
        # the read is outside the transaction, so the second scan meets no lock
        tool = self.root / "scan_tool.py"
        tool.write_text(SCAN_TOOL, encoding="utf-8")
        script = [sys.executable, str(tool), str(ROOT / "core"), str(self.db),
                  str(self.spool), str(self.state)]
        first = subprocess.Popen(script + ["00000000000000000011-a001"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True)
        second = subprocess.Popen(script + ["00000000000000000012-a002"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True)
        out, err = first.communicate(timeout=180)
        out2, err2 = second.communicate(timeout=180)
        self.assertEqual(first.returncode, 0, err)
        self.assertEqual(second.returncode, 0, err2)
        for answer in (json.loads(out), json.loads(out2)):
            self.assertTrue(answer["ok"], answer)
            self.assertEqual(answer["status"], "READY")
        rows = self.events()
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual([row.revision_after for row in rows], [1, 2])


class AgainstTheFake(unittest.TestCase):
    """The same rules on S-PLN-A's shared fake, not on this file's stand-in."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "core" / "tests"))
        from fakes import fake_tracker
        self.fake_module = fake_tracker
        self.fake = fake_tracker.FakeTracker()
        self.addCleanup(sys.path.remove, str(ROOT / "core" / "tests"))

    def scan_fixture(self):
        # the selection is the query's, as a governor builds it from its config
        keys = ["PROJ-1", "PROJ-7", "PROJ-8", "PROJ-4", "PROJ-5", "PROJ-2",
                "PROJ-3"]
        return readiness.scan(self.fake, {"keys": keys}, page_size=10, reads=2)

    def test_the_fixture_board_is_judged_by_readiness(self):
        read = self.scan_fixture()
        self.assertFalse(read.faults, read.faults)
        answer = readiness.judge(read)
        self.assertEqual(answer.status, "READY")
        self.assertIn("PROJ-1", answer.keys())
        reasons = {one["key"]: one["reason"] for one in answer.blocked}
        self.assertEqual(reasons.get("PROJ-4"), "cycle")
        self.assertEqual(reasons.get("PROJ-5"), "cycle")
        # the fake's finished tickets are not on the board at all
        self.assertNotIn("PROJ-2", answer.keys())

    def test_the_fixture_s_cycle_members_are_named(self):
        read = self.scan_fixture()
        answer = readiness.judge(read)
        named = [one for one in answer.blocked if one["reason"] == "cycle"]
        self.assertTrue(named)
        for one in named:
            self.assertTrue(one["cycle"] and one["cycle"].startswith("PROJ-4")
                            or one["cycle"].startswith("PROJ-5"), one["cycle"])

    def test_the_fake_serves_a_short_page_and_readiness_reads_past_it(self):
        # the fake caps a page at two whatever it is asked for
        keys = ["PROJ-1", "PROJ-7", "PROJ-8", "PROJ-4", "PROJ-5"]
        read = readiness.scan(self.fake, {"keys": keys}, page_size=50)
        self.assertFalse(read.faults)
        self.assertGreaterEqual(read.pages, 3)
        self.assertEqual(len({one["key"] for one in read.tickets
                              if "reason" not in one}), 5)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rd-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, document, name="graph.json"):
        path = self.tmp / name
        path.write_text(json.dumps(document) if not isinstance(document, str)
                        else document, encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--graph", name],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def test_a_ready_board_exits_zero(self):
        done = self.run_cli({"tickets": [
            {"key": "DEMO-1", "state": "CODING", "dependencies": []}]})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["ready"][0]["key"], "DEMO-1")

    def test_an_honest_empty_board_exits_zero(self):
        done = self.run_cli({"tickets": []})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], "EMPTY")

    def test_a_blocked_board_exits_three(self):
        done = self.run_cli({"tickets": [
            {"key": "DEMO-1", "state": "BLOCKED", "dependencies": []}]})
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], "BLOCKED")

    def test_a_refused_input_exits_two(self):
        # two of the shapes through the CLI (each run is a process); the rest
        # are refused in-process by Shape and Record
        for document in (["DEMO-1"], {"tickets": [], "query": "abc"}):
            with self.subTest(document=str(document)[:40]):
                done = self.run_cli(document)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertNotIn("Traceback", done.stdout + done.stderr)

    def test_a_missing_graph_file_exits_two(self):
        done = subprocess.run([sys.executable, str(CLI), "--graph",
                               "absent.json"], capture_output=True, text=True,
                              timeout=120, cwd=str(self.tmp))
        self.assertEqual(done.returncode, 2)
        self.assertNotIn("Traceback", done.stderr)

    def test_the_entry_point_as_it_ships(self):
        # the shipped CLI, a relative path from the graph's own folder
        done = self.run_cli({"schema": "bvh.readiness/v1", "tickets": [
            {"key": "DEMO-1", "state": "CODING", "dependencies": []}]})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["digest"],
                         readiness.read_from({"tickets": [
                             {"key": "DEMO-1", "state": "CODING",
                              "dependencies": []}]}).digest)


if __name__ == "__main__":
    unittest.main()
