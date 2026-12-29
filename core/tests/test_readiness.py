#!/usr/bin/env python3
"""TRK-1: the board, judged by the project's own config.

The second review's rulings, scene by scene (2026-12-24):

  * R1 the ticket's own state: only a `workable` word starts work; a done, held
    or unknown word — or no state at all — is blocked with its cause and the
    state named; a blocker is complete only in a `done` word and landed.
  * R2 one link meaning: dependencies are always "must be complete first", the
    adapter normalises, readiness never reverses; `adapter_link` is the adapter's.
  * R3 scan takes a validated config; a dict shaped by hand is refused; one test
    goes from a config file through scan to the judged board.
  * R4 the selection is part of the read, the digest and the event; a selected key
    nobody offered is read and named `selected_key_missing` when it is missing;
    EMPTY only for an epic or milestone selection that answered nothing twice.
  * R5 keys are the provider's shape; R6 an answer with another key is unreadable;
    R7 the handler re-derives the digest and requires a valid read; R8 a failed
    ledger read refuses the record; R11 one normaliser, the duplicate check first,
    an unstable read named; R12 a property test against a plain second count.

Every database and spool is under a temporary directory; the environment and the
working directory are left as the module found them.

Run: python -m unittest discover -s core/tests -v
"""
import datetime
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import project_config  # noqa: E402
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


def config(**overrides):
    """One validated fixture config; the statuses are the project's own words."""
    body = {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-fixture",
        # no `project`: these fixtures judge the board's rules, not one project's
        # keys (the prefix rule lives in project_config's own tests)
        "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                    "statuses": {"workable": ["CODING", "READY"],
                                 "done": ["DONE"],
                                 "held": ["BLOCKED"]}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["A-1", "A-2"]},
        "plan_home": {"kind": "comment"},
        "verification": {"trusted_commands": [["make"]]},
        "settings": {"release_refs": ["refs/heads/release/*"]},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
    }
    for path, value in overrides.items():
        target = body
        parts = path.split(".")
        for step in parts[:-1]:
            target = target[step]
        target[parts[-1]] = value
    return project_config.validate(body)


def ticket(key, state="CODING", dependencies=()):
    return ifc.TicketView(key=key, state=state, revision=1,
                          dependencies=tuple(dependencies))


class FakeTracker(object):
    """The board, a fault, a board that moves, and read_ticket for the rest."""

    def __init__(self, tickets=(), *, page_size=2, cap=None, ignore_paging=False,
                 script=None, fault_page=None, fault=None, moving=False,
                 offboard=None, single=None, junk=None, slow=0.0):
        self.tickets = list(tickets)
        self.page_size = page_size
        self.cap = cap
        self.ignore_paging = ignore_paging
        self.script = script
        self.fault_page = fault_page
        self.fault = fault
        self.moving = moving
        self.offboard = dict(offboard or {})
        self.single = dict(single or {})
        self.junk = junk
        self.slow = slow
        self.calls = []
        self.reads = 0
        self.singles = []

    def list_ready(self, query):
        self.calls.append(dict(query))
        if self.slow:
            time.sleep(self.slow)
        number = int(query.get("page", 1))
        if self.fault_page is not None and number == self.fault_page and \
                self.fault is not None:
            raise self.fault
        if self.junk is not None:
            return self.junk
        board = list(self.tickets)
        if self.moving:
            if number == 1:
                self.reads += 1
            if self.reads % 2 == 0:
                board = board + [ticket("A-9")]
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
        self.singles.append(key)
        if key in self.single:
            value = self.single[key]
            if isinstance(value, BaseException):
                raise value
            return value
        if key in self.offboard:
            value = self.offboard[key]
            if isinstance(value, BaseException):
                raise value
            if isinstance(value, dict):
                return ticket(key, **value)
            return ticket(key, state=value)
        return None


def row(key, state=None, dependencies=(), reason=None, cause=None):
    """A ticket row in the one form `normalise` makes."""
    body = {"key": key, "state": state, "dependencies": list(dependencies)}
    if reason is not None:
        body["reason"] = reason
        body["cause"] = cause
    return body


def read(tickets, config_=None, **kwargs):
    """One judged read built by hand, with board_reads 2 as a real read has."""
    chosen = kwargs.pop("selection", ["A-1"])
    body = readiness.Read(kind="fixture",
                          statuses=(config_ or config())["tracker"]["statuses"],
                          selection={} if chosen is None else {"keys": chosen},
                          tickets=tickets, board_reads=2, pages=1, **kwargs)
    return body


class Board(unittest.TestCase):
    def judge(self, tickets, **kwargs):
        return readiness.judge(read(tickets, **kwargs))

    def test_a_ticket_behind_an_open_blocker_is_not_ready(self):
        answer = self.judge([
            {"key": "A-1", "state": "CODING", "dependencies": []},
            {"key": "A-2", "state": "CODING", "dependencies": ["A-1"]}],
            selection=["A-1", "A-2"])
        self.assertEqual(answer.keys(), ["A-1"])
        self.assertEqual([(one["key"], one["reason"], one["blocker"])
                          for one in answer.blocked],
                         [("A-2", "blocker_not_complete", "A-1")])

    def test_only_a_workable_state_starts_work(self):
        for state, cause in (("DONE", "state_not_workable"),
                             ("BLOCKED", "state_not_workable"),
                             ("Cancelled", "state_unknown"),
                             (None, "state_unknown"),
                             ("", "state_unknown")):
            with self.subTest(state=state):
                answer = self.judge([
                    {"key": "A-1", "state": state, "dependencies": []}])
                self.assertEqual(answer.status, "BLOCKED", state)
                self.assertEqual(answer.blocked[0]["cause"], cause, state)

    def test_a_blocker_done_and_landed_is_complete(self):
        answer = self.judge([
            {"key": "A-1", "state": "CODING", "dependencies": ["OLD-1"]}],
            offboard={"OLD-1": row("OLD-1", "DONE")})
        self.assertEqual(answer.keys(), ["A-1"])
        not_landed = readiness.judge(
            read([{"key": "A-1", "state": "CODING",
                   "dependencies": ["OLD-1"]}],
                 offboard={"OLD-1": row("OLD-1", "DONE")}),
            ledger_states={"OLD-1": "CODING"})
        self.assertEqual(not_landed.blocked[0]["reason"], "not_landed")

    def test_an_unreadable_blocker_blocks_its_dependent(self):
        answer = self.judge([
            {"key": "A-1", "state": "CODING", "dependencies": ["OLD-1"]}],
            offboard={})
        self.assertEqual(answer.blocked[0]["reason"], "blocker_unknown")
        self.assertEqual(answer.blocked[0]["blocker"], "OLD-1")

    def test_a_cycle_blocks_members_and_hangers(self):
        answer = self.judge([
            {"key": "A-1", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-2", "state": "CODING", "dependencies": ["A-1"]},
            {"key": "A-3", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-4", "state": "CODING", "dependencies": []}],
            selection=["A-4"])
        self.assertEqual(answer.keys(), ["A-4"])
        reasons = {one["key"]: one["reason"] for one in answer.blocked}
        self.assertEqual(reasons, {"A-1": "cycle", "A-2": "cycle",
                                   "A-3": "cycle"})

    def test_a_hanger_names_the_cycle_it_hangs_on(self):
        answer = self.judge([
            {"key": "A-1", "state": "CODING", "dependencies": ["A-2"]},
            {"key": "A-2", "state": "CODING", "dependencies": ["A-1"]},
            {"key": "A-3", "state": "CODING", "dependencies": ["A-1"]}],
            selection=["A-3"])
        hanger = [one for one in answer.blocked if one["key"] == "A-3"][0]
        self.assertEqual(hanger["reason"], "cycle")
        self.assertEqual(hanger["cycle"], "A-1 -> A-2 -> A-1")

    def test_the_order_puts_a_blocker_before_its_dependent(self):
        answer = self.judge([
            {"key": "A-2", "state": "CODING", "dependencies": []},
            {"key": "A-1", "state": "CODING", "dependencies": []},
            {"key": "A-3", "state": "CODING", "dependencies": ["A-1"]}],
            selection=["A-1", "A-2"])
        self.assertEqual(answer.keys()[0], "A-1")


class Selection(unittest.TestCase):
    def test_a_selected_key_nobody_offered_is_named(self):
        answer = readiness.judge(read(
            [{"key": "A-1", "state": "CODING", "dependencies": []}],
            selection=["A-1", "A-7"],
            selected={"A-7": row("A-7", reason="selected_key_missing")}))
        self.assertEqual([(one["key"], one["reason"]) for one in answer.blocked],
                         [("A-7", "selected_key_missing")])
        self.assertEqual(answer.keys(), ["A-1"])

    def test_a_selected_key_read_singly_is_judged_by_its_state(self):
        answer = readiness.judge(read(
            [{"key": "A-1", "state": "CODING", "dependencies": []}],
            selection=["A-1", "A-7"],
            selected={"A-7": row("A-7", "CODING")}))
        self.assertEqual(answer.keys(), ["A-1", "A-7"])

    def test_an_epic_selection_that_answers_nothing_twice_is_empty(self):
        answer = readiness.judge(read([], selection=None))
        self.assertEqual(answer.status, "EMPTY")
        # Q2: an unreadable ticket is not "nothing at all"
        broken = read([row("A-1", reason=readiness.UNREADABLE,
                           cause="its dependencies are not a list")],
                      selection=None)
        answer = readiness.judge(broken)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual([(one["key"], one["reason"])
                          for one in answer.blocked], [("A-1", "unreadable")])

    def test_a_keys_selection_that_answers_nothing_is_blocked(self):
        answer = readiness.judge(read(
            [], selection=["A-1"],
            selected={"A-1": row("A-1", reason="selected_key_missing")}))
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.blocked[0]["reason"], "selected_key_missing")

    def test_the_selection_is_in_the_digest_and_the_answer(self):
        one = read([{"key": "A-1", "state": "CODING", "dependencies": []}],
                   selection=["A-1"])
        two = read([{"key": "A-1", "state": "CODING", "dependencies": []}],
                   selection=["A-1", "A-2"])
        self.assertNotEqual(one.digest, two.digest)
        self.assertEqual(readiness.judge(one).as_dict()["selection"],
                         {"keys": ["A-1"]})


class Scan(unittest.TestCase):
    def test_scan_takes_a_validated_config_only(self):
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            readiness.scan(FakeTracker([]), {"selection": {"keys": ["A-1"]}})
        self.assertIn("project_config.validate returned", str(ctx.exception))

    def test_a_config_file_through_scan_to_the_judged_board(self):
        # R3: the whole way, from the file to the answer, no loose parameters
        folder = Path(tempfile.mkdtemp(prefix="rd-"))
        self.addCleanup(shutil.rmtree, folder, True)
        body = {
            "schema": "bvh.project-config/v1", "project_id": "proj-fixture",
            "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                        "statuses": {"workable": ["CODING"], "done": ["DONE"],
                                     "held": []}},
            "code": {"host": "fixture-host"},
            "selection": {"keys": ["A-1", "A-2"]},
            "plan_home": {"kind": "comment"},
            "verification": {"trusted_commands": [["make"]]},
            "settings": {"release_refs": []},
            "policy": {},
            "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
        }
        path = folder / "c.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        validated = project_config.load(path)
        adapter = FakeTracker([ticket("A-1"),
                               ticket("A-2", dependencies=("A-1",))])
        answer = readiness.judge(readiness.scan(adapter, validated))
        self.assertEqual(answer.status, "READY")
        self.assertEqual(answer.keys(), ["A-1"])
        self.assertEqual(answer.blocked[0]["key"], "A-2")

    def test_a_forbidden_and_a_missing_blocker_are_named_apart(self):
        """TRK-1#1 (audit-jb8): a 403 and a 404 both block, each by its own name.

        The sentence names two protocol answers -- a read the tracker forbids
        (403) and a ticket it does not have (404). Both block the dependent; the
        product carries the distinction in the blocker's cause (a refusal's own
        words vs "no such ticket"), and a selected key's absence by its own name
        (`selected_key_missing`).
        """
        adapter = FakeTracker(
            [ticket("A-1", dependencies=("OLD-1", "OLD-2"))],
            offboard={"OLD-1": ifc.InterfaceRefused(
                "TrackerAdapter", "read_ticket", ifc.ADAPTER_REFUSED,
                "403 Forbidden")})
        answer = readiness.judge(readiness.scan(adapter, config()))
        rows = {one.get("key"): one for one in answer.blocked}
        self.assertEqual(rows["A-1"]["reason"], "blocker_unknown", rows["A-1"])
        self.assertEqual(rows["A-1"]["blocker"], "OLD-1", rows["A-1"])
        self.assertEqual(rows["OLD-1"]["reason"], "read_fault", rows["OLD-1"])
        self.assertEqual(rows["OLD-2"]["reason"], "unreadable", rows["OLD-2"])
        self.assertIn("no such ticket", str(rows["OLD-2"].get("cause")),
                      rows["OLD-2"])
        self.assertNotEqual(rows["OLD-1"]["reason"], rows["OLD-2"]["reason"],
                            "a forbidden read and a missing ticket get one name")
        selected = readiness.judge(readiness.scan(
            FakeTracker([ticket("A-1")], single={"A-2": None}), config()))
        self.assertEqual(selected.blocked[0]["reason"], "selected_key_missing",
                         selected.blocked)

    def test_every_page_is_read_and_two_reads_agree(self):
        adapter = FakeTracker([ticket("A-1"), ticket("A-2")], cap=1)
        body = readiness.scan(adapter, config())
        self.assertFalse(body.faults)
        self.assertEqual(len(body.tickets), 2)
        self.assertEqual(body.board_reads, 2)

    def test_a_repeated_page_costs_two_calls_and_is_a_fault(self):
        adapter = FakeTracker([ticket("A-1"), ticket("A-2")], ignore_paging=True)
        body = readiness.scan(adapter, config(), page_size=1)
        self.assertEqual(body.faults[0]["reason"], "pagination_unverified")
        self.assertEqual(len(adapter.calls), 2)

    def test_a_transient_fault_is_a_named_fault(self):
        for fault in (TimeoutError("slow"), ConnectionResetError("reset"),
                      ValueError("odd")):
            with self.subTest(fault=type(fault).__name__):
                body = readiness.scan(FakeTracker([ticket("A-1")], page_size=1,
                                                  fault_page=1, fault=fault),
                                      config())
                self.assertEqual(body.faults[0]["reason"], "read_fault")
                self.assertEqual(readiness.judge(body).status, "BLOCKED")

    def test_a_board_that_will_not_settle_is_a_fault(self):
        body = readiness.scan(FakeTracker([ticket("A-1")], moving=True),
                              config())
        self.assertEqual(body.faults[0]["reason"], "board_moving")

    def test_a_page_size_outside_one_to_a_hundred_is_refused(self):
        for value in (0, 101, -1):
            with self.subTest(value=value):
                with self.assertRaises(ifc.InterfaceRefused):
                    readiness.scan(FakeTracker([]), config(), page_size=value)

    def test_a_key_of_the_wrong_shape_stops_the_scan(self):
        for kind, key, selected in (("fixture", "a-1", ["A-1"]),
                                    ("bitbucket", "ABC-1", ["12"])):
            with self.subTest(kind=kind):
                body = readiness.scan(
                    FakeTracker([ticket(key)]),
                    config(**{"tracker.kind": kind,
                              "selection.keys": selected}))
                self.assertEqual(body.faults[0]["reason"], "unusable_key")

    def test_the_provider_key_shapes(self):
        cases = (("fixture", "MY_P-1"), ("jira", "AB_1-1234567890"),
                 ("bitbucket", "12"), ("github", "7"))
        for kind, key in cases:
            with self.subTest(kind=kind):
                body = readiness.scan(FakeTracker([ticket(key)]),
                                      config(**{"tracker.kind": kind,
                                                "selection.keys": [key]}))
                self.assertFalse(body.faults, body.faults)

    def test_the_project_s_own_bound_on_off_board_blockers(self):
        adapter = FakeTracker([ticket("A-1", dependencies=("X-1", "X-2"))],
                              single={"X-1": ticket("X-1", state="DONE"),
                                      "X-2": ticket("X-2", state="DONE")})
        body = readiness.scan(adapter,
                              config(**{"selection.keys": ["A-1"],
                                        "tracker.blocker_wait": 1}))
        self.assertEqual(body.offboard["X-1"]["state"], "DONE")
        self.assertEqual(body.offboard["X-2"]["reason"], "blocker_not_read")
        answer = readiness.judge(body)
        self.assertEqual(answer.blocked[0]["reason"], "blocker_not_read")

    def test_an_answer_whose_key_is_not_the_key_asked_for_is_unreadable(self):
        adapter = FakeTracker(
            [ticket("A-1", dependencies=("OLD-1",))],
            single={"OLD-1": ticket("C-9", state="DONE")})
        answer = readiness.judge(readiness.scan(adapter, config()))
        self.assertEqual(answer.blocked[0]["reason"], "blocker_unknown")

    def test_a_ticket_twice_with_different_content_is_an_unstable_read(self):
        adapter = FakeTracker(script=[[ticket("A-1")],
                                      [ticket("A-1", dependencies=("A-2",))],
                                      []])
        body = readiness.scan(adapter, config(), page_size=1)
        self.assertEqual(body.faults[0]["reason"], "read_unstable")

    def test_the_duplicate_check_runs_on_unreadable_rows_too(self):
        broken = ticket("A-1")
        object.__setattr__(broken, "dependencies", None)
        adapter = FakeTracker(script=[[broken], [broken], []])
        body = readiness.scan(adapter, config(), page_size=1)
        self.assertEqual(body.faults[0]["reason"], "pagination_unverified")


class Direction(unittest.TestCase):
    def test_dependencies_are_never_reversed(self):
        # R2: whatever the config's link name, the view is already normalised
        for link in ("is blocked by", "blocks"):
            with self.subTest(link=link):
                body = readiness.scan(
                    FakeTracker([ticket("A-1", dependencies=("A-2",)),
                                 ticket("A-2")]),
                    config(**{"tracker.blocks_link": link,
                              "selection.keys": ["A-1", "A-2"]}))
                answer = readiness.judge(body)
                self.assertEqual(answer.keys(), ["A-2"])
                self.assertEqual(answer.blocked[0]["blocker"], "A-2")

    def test_the_adapter_gets_one_link_with_its_direction(self):
        inward = project_config.adapter_link(config())
        outward = project_config.adapter_link(
            config(**{"tracker.blocks_link": "blocks"}))
        self.assertEqual(inward, {"name": "is blocked by",
                                  "direction": "inward"})
        self.assertEqual(outward, {"name": "blocks", "direction": "outward"})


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
        self.config = config()
        self.read = readiness.scan(
            FakeTracker([ticket("A-1"), ticket("A-2", dependencies=("A-1",))]),
            self.config).as_dict()

    def commands(self):
        commands = state_commands.StateCommands(
            self.db, self.spool, self.state,
            handlers=readiness.ReadinessHandlers().mapping())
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
    def test_the_read_becomes_one_event(self):
        answer = self.commands().apply(self.request())
        self.assertTrue(answer.ok, answer)
        rows = self.events()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].payload["digest"], self.read["digest"])
        self.assertEqual(rows[0].payload["selection"], {"keys": ["A-1", "A-2"]})

    def test_a_changed_read_is_refused(self):
        altered = dict(self.read)
        altered["tickets"] = list(altered["tickets"]) + [
            {"key": "A-9", "state": "CODING", "dependencies": []}]
        answer = self.commands().apply(self.request({"read": altered}))
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.SCHEMA_REFUSED)
        self.assertEqual(self.events(), [])

    def test_a_read_without_two_board_reads_is_refused(self):
        altered = dict(self.read, board_reads=0)
        altered.pop("digest", None)
        answer = self.commands().apply(self.request({"read": altered}))
        self.assertFalse(answer.ok, answer)
        self.assertIn(answer.code, (ifc.REQUEST_INVALID, ifc.SCHEMA_REFUSED))

    def test_a_failed_ledger_read_refuses_rather_than_unknown(self):
        # R8: "the ledger does not know it" is a successful query with no row; a
        # query that fails is a refusal of the record
        import sqlite3
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            readiness.ReadinessHandlers._ledger_states(empty, ["A-1"])
        self.assertEqual(ctx.exception.code, ifc.SCHEMA_REFUSED)
        # nobody asked: no query, no answer
        self.assertEqual(
            readiness.ReadinessHandlers._ledger_states(empty, []), {})

    def test_a_successful_query_with_no_row_is_unknown(self):
        # the table is there and holds nothing for this blocker: that is unknown,
        # and the dependent is judged by the tracker alone
        self.assertEqual(
            readiness.ReadinessHandlers._ledger_states(
                ledger_module.Ledger.open(self.db).connection(), ["A-1"]), {})

    def test_every_answer_the_scan_can_give_is_recordable(self):
        """R11: whatever scan answers, the handler records it."""
        cases = {
            "ready": (FakeTracker([ticket("A-1"), ticket("A-2",
                                                         dependencies=("A-1",))]),
                      {"selection.keys": ["A-1", "A-2"]}),
            "blocked": (FakeTracker([ticket("A-1", state="BLOCKED"),
                                     ticket("A-2")]),
                        {"selection.keys": ["A-1", "A-2"]}),
            "fault": (FakeTracker([ticket("A-1")], page_size=1, fault_page=1,
                                  fault=TimeoutError("slow")),
                      {"selection.keys": ["A-1"]}),
            "empty": (FakeTracker([]), {"selection": {"epic": "E-1"}}),
            "cycle": (FakeTracker([ticket("A-1", dependencies=("A-2",)),
                                   ticket("A-2", dependencies=("A-1",))]),
                      {"selection.keys": ["A-1", "A-2"]}),
        }
        commands = self.commands()
        for number, (name, (adapter, changes)) in enumerate(sorted(
                cases.items())):
            with self.subTest(case=name):
                body = readiness.scan(adapter, config(**changes)).as_dict()
                answer = commands.apply(self.request(
                    {"read": body},
                    rid="0000000000000000003%d-%s" % (number, name)))
                self.assertTrue(answer.ok, (name, answer))

    def test_the_same_request_twice_is_one_event(self):
        commands = self.commands()
        self.assertTrue(commands.apply(self.request()).ok)
        self.assertTrue(commands.apply(self.request()).ok)
        self.assertEqual(len(self.events()), 1)

    def test_the_default_clock_writes_a_real_timestamp(self):
        self.assertTrue(self.commands().apply(self.request()).ok)
        at = self.events()[0].at
        parsed = datetime.datetime.strptime(at, "%Y-%m-%dT%H:%M:%S")
        self.assertEqual(parsed.year, datetime.datetime.now().year)


SCAN_TOOL = '''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import ledger as ledger_module
import project_config, readiness, state_commands

class Slow:
    def list_ready(self, query):
        time.sleep(0.3)
        page = int(query.get("page", 1)); size = int(query.get("page_size", 2))
        board = [ifc.TicketView(key="A-1", state="CODING", revision=1)]
        start = (page - 1) * size
        return board[start:start + size]
    def read_ticket(self, key):
        return None

body = json.loads(sys.argv[6])
read = readiness.scan(Slow(), project_config.validate(body))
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
        tool = self.root / "scan_tool.py"
        tool.write_text(SCAN_TOOL, encoding="utf-8")
        body = json.dumps({"schema": "bvh.project-config/v1",
                           "project_id": "proj-fixture",
                           "tracker": {"kind": "fixture",
                                       "statuses": {"workable": ["CODING"],
                                                    "done": ["DONE"], "held": []}},
                           "code": {"host": "fixture-host"},
                           "selection": {"keys": ["A-1"]},
                           "plan_home": {"kind": "comment"},
                           "verification": {"trusted_commands": [["make"]]},
                           "settings": {"release_refs": []}, "policy": {},
                           "data_policy": {"scan": "secret-engine/v1",
                                           "fail_closed": True}})
        script = [sys.executable, str(tool), str(ROOT / "core"), str(self.db),
                  str(self.spool), str(self.state)]
        first = subprocess.Popen(script + ["00000000000000000011-a001", body],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True)
        second = subprocess.Popen(script + ["00000000000000000012-a002", body],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True)
        out, err = first.communicate(timeout=180)
        out2, err2 = second.communicate(timeout=180)
        self.assertEqual(first.returncode, 0, err)
        self.assertEqual(second.returncode, 0, err2)
        for answer in (json.loads(out), json.loads(out2)):
            self.assertTrue(answer["ok"], answer)
        self.assertEqual(len(self.events()), 2)


SEEDS = 20261224
MORE_SEEDS = tuple(range(101, 121))


class Property(unittest.TestCase):
    """Q7: 1,000 boards through scan, judge, read_from and the handler."""

    KEYS = ["P-1", "P-2", "P-3", "P-4", "P-5", "P-6", "P-7", "P-8"]

    def scenario(self, rng):
        size = rng.randint(0, 6)
        keys = self.KEYS[:size]
        states = {key: rng.choice(["CODING", "CODING", "DONE", "BLOCKED",
                                   "odd", None, "x" * 260]) for key in keys}
        links = {key: sorted(set(rng.sample(keys, rng.randint(0, min(2, size)))))
                 for key in keys}
        unreadable = {key for key in keys if rng.random() < 0.1}
        offboard = {}
        for position, key in enumerate(keys):
            for dep in list(links[key]):
                if rng.random() < 0.12:
                    away = "X-%d" % (position + 1)
                    links[key] = [away if one == dep else one
                                  for one in links[key]]
                    offboard[away] = rng.choice(["DONE", "CODING", "odd"])
        # G2: a ring with a finished member, now and then
        if size >= 3 and rng.random() < 0.25:
            ring = rng.sample(keys, 3)
            links[ring[0]] = [ring[1]]
            links[ring[1]] = [ring[2]]
            links[ring[2]] = [ring[0]]
            states[ring[1]] = "DONE"
        # G1: a blocker of another selection, still in work
        if size >= 1 and rng.random() < 0.35:
            away = "X-%d" % (size + 1)
            links[keys[0]] = [away]
            offboard[away] = rng.choice(["CODING", "CODING", "DONE"])
        # an epic selection and a keys selection are exclusive: the config
        # carries one, and the plain calculation has to read the same one
        epic = bool(keys) and rng.random() < 0.25
        selected = [key for key in keys if rng.random() < 0.6]
        missing = [key for key in self.KEYS[size:] if rng.random() < 0.4]
        selection = [] if epic else selected + missing
        if not selection and keys and not epic and rng.random() < 0.5:
            selection = [keys[0]]
        return {"keys": keys, "states": states, "links": links, "epic": epic,
                "unreadable": unreadable, "offboard": offboard,
                "selection": selection,
                "ledger": {key: rng.choice(["DONE", "CODING"])
                           for key in offboard if rng.random() < 0.5},
                "page_size": rng.choice([1, 2, 3, 5, 50, 100]),
                "other_size": rng.choice([2, 7, 100]),
                "moving": rng.random() < 0.1,
                "ignore_paging": rng.random() < 0.05,
                "fault": rng.choice([None, None, None, "page", "ticket",
                                     "foreign"]),
                "shuffle": rng.random() < 0.5}

    def adapter(self, scenario, rng):
        class Fake(object):
            def __init__(inner):
                inner.calls = 0
                inner.reads = 0

            def list_ready(inner, query):
                inner.calls += 1
                page = int(query.get("page", 1))
                number = int(query.get("page_size", 50))
                board = list(inner.body)
                if inner.scenario["moving"] and board:
                    # a board that never settles: every first page flips a ticket
                    if page == 1:
                        inner.reads += 1
                    if inner.reads % 2 == 1:
                        first = board[0]
                        board[0] = ticket(first.key, state="DONE")
                        board = board + [ticket("P-9")]
                if inner.scenario["ignore_paging"]:
                    return board
                if inner.scenario["fault"] == "page" and page == 1:
                    raise TimeoutError("slow")
                size = min(number, inner.cap)
                start = (page - 1) * size
                return board[start:start + size]

            def read_ticket(inner, key):
                if inner.scenario["fault"] == "ticket":
                    raise ConnectionResetError("reset")
                return inner.scenario["singles"].get(key)

        fake = Fake()
        fake.scenario = scenario
        fake.cap = scenario["page_size"]
        fake.body = []
        for key in scenario["keys"]:
            if key in scenario["unreadable"]:
                bad = ticket(key)
                object.__setattr__(bad, "dependencies", None)
                fake.body.append(bad)
            else:
                fake.body.append(ticket(key, state=scenario["states"][key],
                                        dependencies=scenario["links"][key]))
        if scenario["shuffle"]:
            rng.shuffle(fake.body)
        scenario["singles"] = {}
        for key in scenario["selection"]:
            if key in scenario["keys"]:
                continue
            if scenario["fault"] == "foreign" and scenario["keys"]:
                scenario["singles"][key] = ticket(scenario["keys"][0])
            else:
                scenario["singles"][key] = ticket(key, state="CODING")
        for key, state in scenario["offboard"].items():
            scenario["singles"][key] = ticket(key, state=state)
        return fake

    def plain(self, scenario):
        """A second calculation: reachability, then a transitive block."""
        epic = scenario["epic"] or not scenario["selection"]
        keys = [key for key in scenario["keys"]
                if key not in scenario["unreadable"]
                and not (epic and scenario["states"].get(key) == "DONE")]
        done_keys = {key for key in scenario["keys"]
                     if scenario["states"].get(key) == "DONE"}
        workable, done = ("CODING",), ("DONE",)
        states = dict(scenario["states"])
        for key in scenario["unreadable"]:
            # a ticket whose own row cannot be read is not a usable blocker
            states[key] = None
        for key, one in scenario["singles"].items():
            if scenario["fault"] == "ticket":
                # every single read fails: a timeout is not a state
                states[key] = None
                continue
            # a single read that answers with another ticket is no answer at all
            if isinstance(one, ifc.TicketView) and one.key == key:
                states[key] = one.state
            else:
                states[key] = None
        # G2: a finished ticket waits for nobody
        links = {key: [] if scenario["states"].get(key) == "DONE" else
                 list(scenario["links"][key]) for key in keys}

        def reachable(start):
            seen, stack = set(), list(links.get(start, ()))
            while stack:
                key = stack.pop()
                if key in seen:
                    continue
                seen.add(key)
                stack.extend(links.get(key, ()))
            return seen

        cyclic = {key for key in keys if key in reachable(key)}
        blocked_by_cycle = set(cyclic)
        changed = True
        while changed:
            changed = False
            for key in keys:
                if key in blocked_by_cycle:
                    continue
                if any(dep in blocked_by_cycle for dep in links.get(key, ())):
                    blocked_by_cycle.add(key)
                    changed = True
        ready = []
        chosen = None if epic else set(scenario["selection"])
        for key in keys:
            # G1: an epic selection takes the board's own rows; a keys selection
            # takes the keys it names; a blocker read singly is never offered
            if key in blocked_by_cycle:
                continue
            if chosen is not None and key not in chosen:
                continue
            if states.get(key) not in workable:
                continue
            if any(states.get(dep) not in done or
                   scenario["ledger"].get(dep) not in (None, "DONE")
                   for dep in links.get(key, ())):
                continue
            ready.append(key)
        if not epic:
            for key in scenario["selection"]:
                if key in keys or key in scenario["unreadable"]:
                    continue
                if states.get(key) in workable:
                    ready.append(key)
        return ready

    def check_board(self, case, rng, commands=None, number=0):
        """One random board through scan, judge, read_from and the handler."""
        scenario = self.scenario(rng)
        body = {"schema": "bvh.project-config/v1",
                "project_id": "proj-fixture",
                "tracker": {"kind": "fixture",
                            "statuses": {"workable": ["CODING"],
                                         "done": ["DONE"],
                                         "held": ["BLOCKED"]}},
                "code": {"host": "fixture-host"},
                "selection": {"epic": "E-1"} if (scenario["epic"] or not
                                                 scenario["selection"]) else
                {"keys": scenario["selection"]},
                "plan_home": {"kind": "comment"},
                "verification": {"trusted_commands": [["make"]]},
                "settings": {"release_refs": []}, "policy": {},
                "data_policy": {"scan": "secret-engine/v1",
                                "fail_closed": True}}
        config = project_config.validate(body)
        read = readiness.scan(self.adapter(scenario, rng), config,
                              page_size=scenario["page_size"])
        again = readiness.read_from(read.as_dict())
        case.assertEqual(again.digest, read.digest, number)
        answer = readiness.judge(read, ledger_states=scenario["ledger"])
        if read.faults:
            case.assertEqual(answer.status, "BLOCKED", number)
        else:
            plain = self.plain(scenario)
            case.assertEqual(sorted(answer.keys()), sorted(set(plain)), number)
            case.assertTrue(not scenario["selection"] or all(
                one in scenario["selection"] for one in answer.keys()), number)
            seen = [one["key"] for one in answer.ready] + \
                [one["key"] for one in answer.blocked]
            case.assertEqual(len(seen), len(set(seen)), number)
            for key in scenario["selection"]:
                if key in scenario["keys"]:
                    case.assertIn(key, seen, (number, key))
        other = readiness.scan(self.adapter(scenario, rng), config,
                               page_size=scenario["other_size"])
        second = readiness.judge(other, ledger_states=scenario["ledger"])
        case.assertEqual(sorted(second.keys()), sorted(answer.keys()), number)
        # Q7: the same answer for any order, order included (a fault names
        # its page, and that page depends on the page size)
        if not read.faults and not other.faults:
            case.assertEqual(second.as_dict()["blocked"],
                             answer.as_dict()["blocked"], number)
            case.assertEqual(second.as_dict()["ready"],
                             answer.as_dict()["ready"], number)
        if commands is not None:
            request = ifc.StateRequest(
                request_id="%020d-p%d" % (number + 1, number), sid="sid-pln",
                verb="readiness_scan", register_revision=0,
                payload={"project_id": "proj-fixture", "read": read.as_dict()},
                requested_at="2026-12-24T00:00:00")
            recorded = commands.apply(request)
            case.assertTrue(recorded.ok, (number, recorded.code))
        return answer

    def test_a_thousand_boards_through_the_whole_way(self):
        rng = random.Random(SEEDS)
        started = time.time()
        root = Path(tempfile.mkdtemp(prefix="rd-"))
        self.addCleanup(shutil.rmtree, root, True)
        db, spool, state = root / "control.db", root / "spool", root / "state"
        spool.mkdir()
        state.mkdir()
        ledger_module.Ledger.create(db).close()
        commands = state_commands.StateCommands(
            db, spool, state, handlers=readiness.ReadinessHandlers().mapping())
        # a throw-away store in a temp folder: durability is not what this test
        # measures, and a commit per board would cost more than the check
        commands._conn.execute("PRAGMA synchronous=OFF")
        commands._conn.execute("PRAGMA journal_mode=MEMORY")
        self.addCleanup(commands.close)
        for number in range(1000):
            self.check_board(self, rng, commands=commands, number=number)
        self.assertLess(time.time() - started, 30.0)



class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rd-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, document, name="graph.json"):
        path = self.tmp / name
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--graph", name],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def document(self, tickets):
        tickets = [dict(one, source=one.get("source", "board"))
                   for one in tickets]
        body = readiness.Read(kind="fixture",
                              statuses={"workable": ["CODING"], "done": ["DONE"],
                                        "held": []},
                              selection={"epic": "E-1"}, tickets=tickets,
                              board_reads=2, pages=1)
        return body.as_dict()

    def test_a_ready_board_exits_zero(self):
        done = self.run_cli(self.document([{"key": "A-1", "state": "CODING",
                                            "dependencies": []}]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_an_honest_empty_board_exits_zero(self):
        done = self.run_cli(self.document([]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_blocked_board_exits_three(self):
        done = self.run_cli(self.document([{"key": "A-1", "state": "BLOCKED",
                                            "dependencies": []}]))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)

    def test_a_refused_input_exits_two(self):
        for document in (["DEMO-1"], {"tickets": [], "kind": "nope"}):
            with self.subTest(document=str(document)[:30]):
                done = self.run_cli(document) if isinstance(document, dict) \
                    else subprocess.run([sys.executable, str(CLI), "--graph",
                                         "graph.json"], capture_output=True,
                                        text=True, timeout=120,
                                        cwd=str(self.tmp))
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertNotIn("Traceback", done.stdout + done.stderr)

    def test_the_entry_point_as_it_ships(self):
        done = self.run_cli(self.document([{"key": "A-1", "state": "CODING",
                                            "dependencies": []}]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["status"], "READY")


class OneDoor(unittest.TestCase):
    """Q1: every ticket comes through `normalise`, and the read is checked."""

    def test_a_singly_read_selected_key_keeps_its_blockers(self):
        # blocker 1: the old code dropped them and called it ready
        board = [row("A-2", "CODING", [])]
        single = {"A-1": row("A-1", "CODING", ["A-2"])}
        answer = readiness.judge(read(board, selection=["A-1", "A-2"],
                                      selected=single))
        self.assertEqual(answer.keys(), ["A-2"])
        self.assertEqual([(one["key"], one["reason"], one["blocker"])
                          for one in answer.blocked],
                         [("A-1", "blocker_not_complete", "A-2")])

    def test_a_singly_read_key_with_unreadable_links_is_unreadable(self):
        single = {"A-1": row("A-1", "CODING", [], reason=readiness.UNREADABLE,
                             cause="its dependencies are not a list")}
        answer = readiness.judge(read([], selection=["A-1"], selected=single))
        self.assertEqual(answer.blocked[0]["reason"], "unreadable")

    def test_a_foreign_answer_for_a_selected_key_is_unreadable(self):
        adapter = FakeTracker([ticket("A-2")],
                              single={"A-1": ticket("C-9", state="CODING")})
        answer = readiness.judge(readiness.scan(
            adapter, config(**{"selection.keys": ["A-1", "A-2"]})))
        self.assertEqual([(one["key"], one["reason"])
                          for one in answer.blocked], [("A-1", "unreadable")])

    def test_the_state_is_kept_whole_up_to_255(self):
        long_state = "S" * 43
        body = config(**{"tracker.statuses.workable": [long_state]})
        answer = readiness.judge(read([row("A-1", long_state, [])],
                                      config_=body))
        self.assertEqual(answer.keys(), ["A-1"])
        too_long = "S" * 256
        row_, shape = readiness.normalise(
            ticket("A-1", state=too_long), "fixture")
        self.assertIsNone(shape)
        self.assertEqual(row_["reason"], "unreadable")
        self.assertIsNone(row_["state"])
        answer = readiness.judge(read([row_], config_=config()))
        self.assertEqual(answer.blocked[0]["reason"], "unreadable")

    def test_a_document_is_checked_like_the_scan_s_end(self):
        good = readiness.scan(FakeTracker([ticket("A-1")]), config()).as_dict()
        cases = {}
        wrong_key = json.loads(json.dumps(good))
        wrong_key["tickets"][0]["key"] = "A-1\n"
        wrong_key.pop("digest")
        cases["a key of the wrong shape"] = wrong_key
        twice = json.loads(json.dumps(good))
        twice["tickets"] = twice["tickets"] + [
            {"key": "A-1", "state": "DONE", "dependencies": []}]
        twice.pop("digest")
        cases["one ticket twice, differently"] = twice
        unknown = json.loads(json.dumps(good))
        unknown["tickets"][0]["reason"] = "because I say so"
        unknown.pop("digest")
        cases["a reason nobody defined"] = unknown
        no_digest = json.loads(json.dumps(good))
        no_digest.pop("digest")
        cases["no digest"] = no_digest
        null_digest = json.loads(json.dumps(good))
        null_digest["digest"] = None
        cases["a null digest"] = null_digest
        no_reads = json.loads(json.dumps(good))
        no_reads["board_reads"] = 0
        no_reads.pop("digest")
        cases["no board reads"] = no_reads
        for name, document in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ifc.InterfaceRefused):
                    readiness.read_from(document)

    def test_the_first_unreadable_copy_is_not_kept(self):
        # blocker 4: the same ticket, readable then unreadable, in one read
        adapter = FakeTracker(script=[[ticket("A-1")],
                                      [ticket("A-1", state="CODING")],
                                      []])
        broken = ticket("A-1")
        object.__setattr__(broken, "dependencies", None)
        adapter = FakeTracker(script=[[broken], [ticket("A-1")], []])
        body = readiness.scan(adapter, config(**{"selection.keys": ["A-1"]}),
                              page_size=1)
        self.assertEqual(body.faults[0]["reason"], "read_unstable")

    def test_a_ticket_nobody_selected_is_not_ready(self):
        answer = readiness.judge(read([row("A-1", "CODING", []),
                                       row("A-9", "CODING", [])],
                                      selection=["A-1"]))
        self.assertEqual(answer.keys(), ["A-1"])
        self.assertEqual([(one["key"], one["reason"]) for one in answer.blocked],
                         [("A-9", "not_selected")])

    def test_a_timeout_on_a_selected_key_is_a_read_fault(self):
        adapter = FakeTracker([ticket("A-2")],
                              single={"A-1": TimeoutError("slow")})
        answer = readiness.judge(readiness.scan(
            adapter, config(**{"selection.keys": ["A-1", "A-2"]})))
        reasons = {one["key"]: one["reason"] for one in answer.blocked}
        self.assertEqual(reasons["A-1"], "read_fault")

    def test_a_far_hanger_names_the_cycle_it_hangs_on(self):
        rows = [row("A-1", "CODING", ["A-2"]), row("A-2", "CODING", ["A-1"]),
                row("A-3", "CODING", ["A-1"]), row("A-4", "CODING", ["A-3"]),
                row("A-5", "CODING", ["A-4"])]
        answer = readiness.judge(read(rows, selection=["A-5"]))
        names = {one["key"]: one.get("cycle") for one in answer.blocked}
        self.assertEqual(names["A-3"], "A-1 -> A-2 -> A-1")
        self.assertEqual(names["A-4"], "A-1 -> A-2 -> A-1")
        self.assertEqual(names["A-5"], "A-1 -> A-2 -> A-1")

    def test_an_epic_of_unreadable_tickets_is_blocked_not_empty(self):
        # blocker 2: "EMPTY" was recorded for a board of unreadable tickets
        rows = [row("A-1", reason=readiness.UNREADABLE, cause="no links"),
                row("A-2", reason=readiness.UNREADABLE, cause="no links")]
        answer = readiness.judge(read(rows, selection=None))
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(sorted(one["key"] for one in answer.blocked),
                         ["A-1", "A-2"])

    def test_a_fault_detail_goes_through_printable(self):
        read_ = readiness.Read(kind="fixture",
                               statuses=config()["tracker"]["statuses"],
                               selection={"keys": ["A-1"]}, tickets=[],
                               faults=[{"reason": "read_fault",
                                        "detail": "boom \ud800 here",
                                        "page": 1}], board_reads=0)
        answer = readiness.judge(read_)
        self.assertNotIn("\ud800", json.dumps(answer.as_dict()))


class ThirdCli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rd-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, document):
        path = self.tmp / "graph.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--graph", "graph.json"],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def document(self, rows, selection=None):
        rows = [dict(one, source=one.get("source", "board")) for one in rows]
        return readiness.Read(
            kind="fixture",
            statuses={"workable": ["CODING"], "done": ["DONE"], "held": []},
            selection=selection or {"epic": "E-1"}, tickets=rows,
            board_reads=2, pages=1).as_dict()

    def test_an_unreadable_board_exits_three(self):
        done = self.run_cli(self.document([
            row("A-1", reason=readiness.UNREADABLE, cause="no links")]))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], "BLOCKED")

    def test_a_state_with_a_lone_surrogate_exits_two_without_a_traceback(self):
        document = {"schema": "bvh.readiness/v1", "kind": "fixture",
                    "statuses": {"workable": ["CODING"], "done": ["DONE"],
                                 "held": []},
                    "selection": {"epic": "E-1"},
                    "tickets": [{"key": "A-1", "state": "\ud800",
                                 "dependencies": []}],
                    "offboard": {}, "selected": {}, "faults": [], "pages": 1,
                    "board_reads": 2, "digest": "0" * 64}
        done = self.run_cli(document)
        self.assertIn(done.returncode, (2, 3), done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)


class LeadRound(unittest.TestCase):
    """The lead's round: G1 and G2 as small scenes, and the 20 seeds."""

    def config(self, selection):
        return config(selection=selection)

    def scan(self, selection, board, offboard=None):
        class Adapter(object):
            def list_ready(inner, query):
                size = query["page_size"]
                start = (query["page"] - 1) * size
                return board[start:start + size]

            def read_ticket(inner, key):
                return (offboard or {}).get(key)
        return readiness.judge(readiness.scan(Adapter(),
                                             self.config(selection)))

    def test_g1_a_blocker_in_work_is_never_offered(self):
        # a blocker of another epic, still in work: no false READY
        for selection in ({"epic": "E-1"}, {"milestone": "M-1"},
                          {"keys": ["A-1"]}):
            with self.subTest(selection=selection):
                answer = self.scan(selection,
                                   [ticket("A-1", dependencies=("Z-9",))],
                                   {"Z-9": ticket("Z-9", state="CODING")})
                self.assertEqual(answer.keys(), [])
                reasons = {one["key"]: one["reason"] for one in answer.blocked}
                self.assertEqual(reasons["Z-9"], "not_selected")
                self.assertEqual(reasons["A-1"], "blocker_not_complete")

    def test_g1_the_read_says_where_each_row_came_from(self):
        body = self.scan({"epic": "E-1"},
                         [ticket("A-1", dependencies=("Z-9",))],
                         {"Z-9": ticket("Z-9", state="CODING")})
        self.assertTrue(body.digest)
        document = readiness.scan(
            type("A", (object,), {"list_ready": lambda inner, q: [
                ticket("A-1", dependencies=("Z-9",))][
                    (q["page"] - 1) * q["page_size"]:q["page"] * q["page_size"]],
             "read_ticket": lambda inner, key: ticket(key, state="CODING")})(),
            self.config({"epic": "E-1"})).as_dict()
        self.assertEqual(document["tickets"][0]["source"], "board")
        self.assertEqual(document["offboard"]["Z-9"]["source"], "offboard")
        without = json.loads(json.dumps(document))
        del without["tickets"][0]["source"]
        with self.assertRaises(ifc.InterfaceRefused):
            readiness.read_from(without)

    def test_g2_a_ring_through_a_finished_ticket_is_not_a_cycle(self):
        answer = self.scan({"epic": "E-1"},
                           [ticket("A-1", dependencies=("A-2",)),
                            ticket("A-2", state="DONE", dependencies=("A-3",)),
                            ticket("A-3", dependencies=("A-1",))])
        self.assertEqual(answer.keys(), ["A-1"])
        reasons = {one["key"]: one["reason"] for one in answer.blocked}
        self.assertEqual(reasons["A-3"], "blocker_not_complete")

    def test_g2_the_same_ring_with_an_unreadable_member(self):
        broken = ticket("A-3")
        object.__setattr__(broken, "dependencies", None)
        answer = self.scan({"epic": "E-1"},
                           [ticket("A-1", dependencies=("A-2",)),
                            ticket("A-2", state="DONE", dependencies=("A-3",)),
                            broken])
        self.assertEqual(answer.keys(), ["A-1"])
        reasons = {one["key"]: one["reason"] for one in answer.blocked}
        self.assertEqual(reasons["A-3"], "unreadable")

    def test_the_twenty_seeds(self):
        for seed in MORE_SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                case = Property("test_a_thousand_boards_through_the_whole_way")
                for number in range(50):
                    case.check_board(self, rng, number=number)


class RegistrySeed(unittest.TestCase):
    """The control the registry ships, through the module's own CLI.

    The registry's seed and twin are the documents a change of the read form
    breaks first; this runs them as the seed runner does, so that break is this
    module's red test and not the runner's.
    """

    ROW = ROOT / "docs" / "controls" / "registry" / "readiness.json"
    CONTROL = "ctl-trk-1-readiness"

    def control(self):
        document = json.loads(self.ROW.read_text(encoding="utf-8"))
        for one in document["controls"]:
            if one["id"] == self.CONTROL:
                return one
        self.fail("%s is not in %s" % (self.CONTROL, self.ROW))

    def run_side(self, spec):
        folder = Path(tempfile.mkdtemp(prefix="readiness-seed-"))
        self.addCleanup(shutil.rmtree, folder, True)
        for name, content in (spec.get("files") or {}).items():
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(ROOT / "core" / "readiness.py"),
             "--graph", str(folder / "graph.json")],
            capture_output=True, text=True, encoding="utf-8", errors="replace")

    def test_the_registrys_seed_and_twin_through_the_cli(self):
        control = self.control()
        seed, twin = control["seed"], control["twin"]
        ran = self.run_side(seed)
        self.assertEqual(ran.returncode, seed["expect_exit"],
                         ran.stdout + ran.stderr)
        self.assertIn('"code": "%s"' % seed["expect_code"], ran.stdout)
        clean = self.run_side(twin)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for name, spec in (("seed", seed), ("twin", twin)):
            for file_name, content in (spec.get("files") or {}).items():
                graph = json.loads(content)
                for row in graph.get("tickets") or []:
                    self.assertIn(row.get("source"), readiness.SOURCES,
                                  "%s/%s: a ticket row without a source"
                                  % (name, file_name))


if __name__ == "__main__":
    unittest.main()
