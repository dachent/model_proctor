#!/usr/bin/env python3
"""TRK-1: readiness from the tracker's dependency graph.

What this suite pins (plan line 186, TRK-1; 5.1 R043):

  * a cycle is refused and names its keys, and so is a ticket that depends on
    itself: a cyclic graph is a refused input, never an order;
  * a 403/404 read is BLOCKED with the page named, never an empty list that looks
    like a quiet board (D4);
  * every page is read, and paging that cannot be shown complete is BLOCKED with
    its own reason -- an adapter that repeats a page is not a one-page board;
  * the answer is one deterministic eligibility order: a dependency before its
    dependent, ties by key, so two ticks dispatch the same ticket;
  * no ready work is one `decision` event through `StateCommands.apply` for the
    module's own verb, so the escalation GOV-1 acts on is a ledger row.

The adapter here is a local fake (`FakeTracker`): S-PLN-A's shared fakes were
not on the branch when this lane was cut, and the lane report says so.

Every database and spool here is created under a temporary directory; the
environment and the working directory are left as the module found them.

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


def ticket(key, *dependencies):
    return ifc.TicketView(key=key, state="READY", revision=1,
                          dependencies=tuple(dependencies))


class FakeTracker(object):
    """Pages, a capped page, an unreadable page, a page that repeats itself."""

    def __init__(self, tickets=(), page_size=2, unknown_page=None,
                 ignore_paging=False, answer=None, cap=None, script=None):
        self.tickets = list(tickets)
        self.page_size = page_size
        self.unknown_page = unknown_page
        self.ignore_paging = ignore_paging
        self.answer = answer
        self.cap = cap
        self.script = script
        self.calls = []

    def list_ready(self, query):
        self.calls.append(dict(query))
        number = int(query.get("page", 1))
        if self.unknown_page is not None and number == self.unknown_page:
            raise ifc.InterfaceRefused("FakeTracker", "list_ready",
                                       ifc.ADAPTER_UNKNOWN,
                                       "403 on page %d" % number)
        if self.answer is not None:
            return self.answer
        if self.script is not None:
            return list(self.script[number - 1]) if number <= len(self.script) \
                else []
        if self.ignore_paging:
            return list(self.tickets)
        size = int(query.get("page_size", self.page_size))
        if self.cap is not None:
            size = min(size, self.cap)
        start = (number - 1) * size
        return self.tickets[start:start + size]


class Pages(unittest.TestCase):
    def test_every_page_is_read(self):
        adapter = FakeTracker([ticket("DEMO-3"), ticket("DEMO-1"),
                               ticket("DEMO-2")])
        answer = readiness.ready(adapter, {}, page_size=2)
        self.assertEqual(answer.status, "READY")
        self.assertEqual([one.key for one in answer.ready],
                         ["DEMO-1", "DEMO-2", "DEMO-3"])
        self.assertEqual(answer.pages, 2)
        self.assertEqual([call["page"] for call in adapter.calls], [1, 2, 3])
        self.assertEqual([call["page_size"] for call in adapter.calls], [2, 2, 2])

    def test_a_short_page_is_not_the_end(self):
        # the server caps the page below what was asked: a short page is only a
        # short page, and the rest is still to come
        adapter = FakeTracker([ticket("DEMO-%d" % n) for n in range(1, 5)],
                              cap=2)
        answer = readiness.ready(adapter, {}, page_size=10)
        self.assertEqual(answer.status, "READY")
        self.assertEqual([one.key for one in answer.ready],
                         ["DEMO-1", "DEMO-2", "DEMO-3", "DEMO-4"])
        self.assertEqual(answer.pages, 2)
        self.assertEqual([call["page"] for call in adapter.calls], [1, 2, 3])

    def test_an_empty_page_reads_the_board_whole(self):
        adapter = FakeTracker([ticket("DEMO-1")])
        answer = readiness.ready(adapter, {}, page_size=2)
        self.assertEqual(answer.status, "READY")
        self.assertEqual(answer.pages, 1)
        self.assertEqual(len(adapter.calls), 2)

    def test_a_ticket_on_two_pages_counts_once(self):
        adapter = FakeTracker(script=[[ticket("DEMO-1"), ticket("DEMO-2")],
                                      [ticket("DEMO-2"), ticket("DEMO-3")],
                                      []])
        answer = readiness.ready(adapter, {}, page_size=2)
        self.assertEqual(answer.status, "READY")
        self.assertEqual([one.key for one in answer.ready],
                         ["DEMO-1", "DEMO-2", "DEMO-3"])

    def test_a_repeated_page_is_not_a_short_board(self):
        adapter = FakeTracker([ticket("DEMO-1"), ticket("DEMO-2"),
                               ticket("DEMO-3")], ignore_paging=True)
        answer = readiness.ready(adapter, {}, page_size=1)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "pagination_unverified")
        self.assertEqual(answer.ready, ())
        self.assertEqual(answer.blocked[0]["detail"], "no_new_tickets")
        self.assertEqual(answer.blocked[0]["page"], 2)

    def test_a_page_with_nothing_new_is_unverified(self):
        adapter = FakeTracker(script=[[ticket("DEMO-1"), ticket("DEMO-2")],
                                      [ticket("DEMO-2"), ticket("DEMO-1")]])
        answer = readiness.ready(adapter, {}, page_size=2)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "pagination_unverified")
        self.assertEqual(answer.blocked[0]["repeated"], ["DEMO-2", "DEMO-1"])

    def test_an_answer_that_is_not_a_page_is_blocked(self):
        answer = readiness.ready(FakeTracker(answer=None, tickets=[]), {},
                                 page_size=2)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "no_ready_work")
        answer = readiness.ready(FakeTracker(answer=42), {}, page_size=2)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "answer_not_a_page")
        self.assertEqual(answer.blocked[0]["got"], "int")

    def test_a_page_of_something_that_is_not_a_ticket_is_blocked(self):
        answer = readiness.ready(FakeTracker(answer=["DEMO-1"]), {})
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "answer_not_a_page")
        self.assertEqual(answer.blocked[0]["got"], "str")

    def test_a_page_size_that_is_not_a_whole_number_is_refused(self):
        for value in ("5", 1.5, True):
            with self.subTest(value=value):
                with self.assertRaises(ifc.InterfaceRefused) as ctx:
                    readiness.ready(FakeTracker([]), {}, page_size=value)
                self.assertEqual(ctx.exception.code, ifc.ARGUMENT_MISSING)

    def test_more_pages_than_the_cap_is_unverified(self):
        adapter = FakeTracker([ticket("DEMO-%d" % n) for n in range(10)],
                              ignore_paging=False)
        answer = readiness.ready(adapter, {}, page_size=1, max_pages=3)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "pagination_unverified")
        self.assertEqual(answer.blocked[0]["detail"], "page_cap")
        self.assertEqual(answer.blocked[0]["max_pages"], 3)

    def test_the_query_is_carried_to_the_adapter(self):
        adapter = FakeTracker([ticket("DEMO-1")])
        readiness.ready(adapter, {"project_id": "proj-fixture", "epic": "EPIC-1"},
                        page_size=2)
        self.assertEqual(adapter.calls[0]["project_id"], "proj-fixture")
        self.assertEqual(adapter.calls[0]["epic"], "EPIC-1")


class Graph(unittest.TestCase):
    def test_a_cycle_is_refused(self):
        adapter = FakeTracker([ticket("DEMO-1", "DEMO-2"),
                               ticket("DEMO-2", "DEMO-1")])
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            readiness.ready(adapter, {})
        self.assertEqual(ctx.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("cycle", str(ctx.exception))
        self.assertIn("DEMO-1", str(ctx.exception))
        self.assertIn("DEMO-2", str(ctx.exception))

    def test_a_ticket_that_depends_on_itself_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            readiness.ready(FakeTracker([ticket("DEMO-1", "DEMO-1")]), {})
        self.assertIn("DEMO-1", str(ctx.exception))

    def test_a_403_is_blocked_not_empty(self):
        adapter = FakeTracker([ticket("DEMO-1"), ticket("DEMO-2")],
                              unknown_page=2)
        answer = readiness.ready(adapter, {}, page_size=1)
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "adapter_unknown")
        self.assertEqual(answer.blocked[0]["page"], 2)
        self.assertEqual(answer.blocked[0]["code"], ifc.ADAPTER_UNKNOWN)
        self.assertEqual(answer.pages, 1)
        # the page it did read is not reported as the whole board
        self.assertEqual(answer.ready, ())

    def test_a_first_page_a_403_is_still_blocked(self):
        answer = readiness.ready(FakeTracker(unknown_page=1), {})
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "adapter_unknown")
        self.assertEqual(answer.blocked[0]["page"], 1)

    def test_no_ready_work_is_blocked_with_a_reason(self):
        answer = readiness.ready(FakeTracker([]), {})
        self.assertEqual(answer.status, "BLOCKED")
        self.assertEqual(answer.reason, "no_ready_work")
        self.assertEqual(answer.ready, ())
        self.assertEqual(answer.blocked[0]["reason"], "no_ready_work")

    def test_a_dependency_outside_the_ready_set_does_not_block(self):
        # the adapter said this ticket is ready, so its finished dependency is
        # not a reason to withhold it
        answer = readiness.ready(FakeTracker([ticket("DEMO-1", "DEMO-0")]), {})
        self.assertEqual(answer.status, "READY")
        self.assertEqual([one.key for one in answer.ready], ["DEMO-1"])

    def test_the_order_puts_a_dependency_first(self):
        adapter = FakeTracker([ticket("DEMO-1"), ticket("DEMO-2", "DEMO-1"),
                               ticket("DEMO-3", "DEMO-2")], page_size=10)
        answer = readiness.ready(adapter, {}, page_size=10)
        self.assertEqual([one.key for one in answer.ready],
                         ["DEMO-1", "DEMO-2", "DEMO-3"])

    def test_the_order_is_the_same_twice(self):
        adapter = FakeTracker([ticket("DEMO-2", "DEMO-1"), ticket("DEMO-1"),
                               ticket("DEMO-0")], page_size=10)
        one = readiness.ready(adapter, {}, page_size=10)
        two = readiness.ready(adapter, {}, page_size=10)
        self.assertEqual([one.key for one in one.ready],
                         [one.key for one in two.ready])
        self.assertEqual(one.as_dict()["ready"], two.as_dict()["ready"])

    def test_unblocked_tickets_come_before_tied_ones(self):
        adapter = FakeTracker([ticket("DEMO-9", "DEMO-1"), ticket("DEMO-2"),
                               ticket("DEMO-1")], page_size=10)
        answer = readiness.ready(adapter, {}, page_size=10)
        self.assertEqual([one.key for one in answer.ready],
                         ["DEMO-1", "DEMO-2", "DEMO-9"])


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

    def commands(self, adapter):
        handlers = readiness.ReadinessHandlers(adapter)
        commands = state_commands.StateCommands(self.db, self.spool, self.state,
                                                handlers=handlers.mapping())
        self.addCleanup(commands.close)
        return commands

    def request(self, payload, rid="00000000000000000001-r001"):
        return ifc.StateRequest(request_id=rid, sid="sid-pln", verb="readiness_scan",
                                register_revision=0, payload=payload,
                                requested_at="2026-12-24T00:00:00")

    def events(self, entity_id="proj-fixture"):
        return ledger_module.Ledger.open(self.db).events("readiness", entity_id)


class Record(_Store):
    def test_no_ready_work_is_one_blocked_decision_event(self):
        commands = self.commands(FakeTracker([]))
        answer = commands.apply(self.request({"project_id": "proj-fixture"}))
        self.assertTrue(answer.ok, answer)
        self.assertEqual(answer.payload["status"], "BLOCKED")
        self.assertEqual(answer.payload["reason"], "no_ready_work")
        rows = self.events()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].kind, "decision")
        self.assertEqual(rows[0].payload["status"], "BLOCKED")
        self.assertEqual(rows[0].payload["reason"], "no_ready_work")

    def test_a_read_board_is_recorded_with_its_order(self):
        commands = self.commands(FakeTracker([ticket("DEMO-2", "DEMO-1"),
                                              ticket("DEMO-1")], page_size=10))
        answer = commands.apply(self.request(
            {"project_id": "proj-fixture", "query": {}, "page_size": 10}))
        self.assertTrue(answer.ok, answer)
        self.assertEqual(answer.payload["status"], "READY")
        self.assertEqual(answer.payload["ready"], ["DEMO-1", "DEMO-2"])
        rows = self.events()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].payload["ready"], ["DEMO-1", "DEMO-2"])

    def test_the_blocked_page_is_named_in_the_record(self):
        commands = self.commands(FakeTracker([ticket("DEMO-1")],
                                             unknown_page=1))
        answer = commands.apply(self.request({"project_id": "proj-fixture"}))
        self.assertTrue(answer.ok, answer)
        rows = self.events()
        self.assertEqual(rows[0].payload["reason"], "adapter_unknown")
        self.assertEqual(rows[0].payload["blocked"][0]["code"],
                         ifc.ADAPTER_UNKNOWN)
        self.assertEqual(rows[0].payload["blocked"][0]["reason"],
                         "adapter_unknown")
        self.assertEqual(rows[0].payload["blocked"][0]["page"], 1)

    def test_a_scan_without_a_project_is_refused(self):
        commands = self.commands(FakeTracker([ticket("DEMO-1")]))
        answer = commands.apply(self.request({}))
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.events("anything"), [])

    def test_the_cycle_is_the_refused_answer(self):
        commands = self.commands(FakeTracker([ticket("DEMO-1", "DEMO-2"),
                                              ticket("DEMO-2", "DEMO-1")]))
        answer = commands.apply(self.request({"project_id": "proj-fixture"}))
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.SCHEMA_REFUSED)
        self.assertIn("cycle", answer.payload.get("detail", ""))

    def test_the_same_request_twice_is_one_event(self):
        commands = self.commands(FakeTracker([ticket("DEMO-1")]))
        request = self.request({"project_id": "proj-fixture"})
        first = commands.apply(request)
        again = commands.apply(request)
        self.assertTrue(first.ok and again.ok, (first, again))
        self.assertEqual(first.payload["ready"], again.payload["ready"])
        self.assertEqual(len(self.events()), 1)

    def test_a_restart_still_answers_and_adds_no_event(self):
        commands = self.commands(FakeTracker([ticket("DEMO-1")]))
        request = self.request({"project_id": "proj-fixture"})
        self.assertTrue(commands.apply(request).ok)
        commands.close()
        # a new writer over the same store: the request is answered, not re-run
        second = self.commands(FakeTracker([ticket("DEMO-2")]))
        answer = second.apply(request)
        self.assertTrue(answer.ok, answer)
        self.assertEqual(answer.payload["ready"], ["DEMO-1"])
        self.assertEqual(len(self.events()), 1)

    def test_a_new_request_after_a_restart_is_the_next_revision(self):
        commands = self.commands(FakeTracker([ticket("DEMO-1")]))
        self.assertTrue(commands.apply(self.request(
            {"project_id": "proj-fixture"}, rid="00000000000000000001-r001")).ok)
        commands.close()
        second = self.commands(FakeTracker([ticket("DEMO-2")]))
        self.assertTrue(second.apply(self.request(
            {"project_id": "proj-fixture"}, rid="00000000000000000002-r002")).ok)
        rows = self.events()
        self.assertEqual([row.revision_after for row in rows], [1, 2])

    def test_the_default_clock_writes_a_real_timestamp(self):
        # no clock injected: the handler's event time is the machine's
        commands = self.commands(FakeTracker([ticket("DEMO-1")]))
        self.assertTrue(commands.apply(self.request(
            {"project_id": "proj-fixture"})).ok)
        at = self.events()[0].at
        parsed = datetime.datetime.strptime(at, "%Y-%m-%dT%H:%M:%S")
        self.assertEqual(parsed.year, datetime.datetime.now().year)

    def test_a_wrong_shaped_payload_is_a_refused_answer(self):
        commands = self.commands(FakeTracker([ticket("DEMO-1")]))
        for payload in ({"project_id": 3},
                        {"project_id": "proj-fixture", "query": []},
                        {"project_id": "proj-fixture", "page_size": "5"}):
            with self.subTest(payload=payload):
                answer = commands.apply(self.request(payload))
                self.assertFalse(answer.ok, answer)
                self.assertIn(answer.code, (ifc.REQUEST_INVALID,
                                            ifc.ARGUMENT_MISSING))


class Shape(unittest.TestCase):
    """A graph document that is not the shape is one typed refusal."""

    CASES = (
        ("not an object", ["DEMO-1"]),
        ("tickets missing", {"schema": "bvh.readiness/v1"}),
        ("tickets is an object", {"tickets": {"DEMO-1": []}}),
        ("a ticket is a list", {"tickets": [["DEMO-1"]]}),
        ("a ticket has no key", {"tickets": [{"dependencies": []}]}),
        ("dependencies is text", {"tickets": [{"key": "DEMO-1",
                                               "dependencies": "DEMO-2"}]}),
        ("a dependency is a number", {"tickets": [{"key": "DEMO-1",
                                                   "dependencies": [2]}]}),
        ("revision is text", {"tickets": [{"key": "DEMO-1", "revision": "1"}]}),
        ("an unknown ticket key", {"tickets": [{"key": "DEMO-1", "colour": 2}]}),
        ("an unknown document key", {"tickets": [], "extra": 1}),
        ("another schema", {"schema": "bvh.readiness/v2", "tickets": []}),
    )

    def test_every_wrong_graph_shape_is_one_typed_refusal(self):
        for name, document in self.CASES:
            with self.subTest(case=name):
                with self.assertRaises(ifc.InterfaceRefused) as ctx:
                    readiness._tickets_from(document)
                self.assertEqual(ctx.exception.code, ifc.SCHEMA_REFUSED, name)
        self.assertEqual(len(self.CASES), 11)

    def test_a_row_that_is_not_an_object_says_so(self):
        # the row guard is what names the fault; the key check behind it would
        # otherwise refuse the same row as an unknown key
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            readiness._tickets_from({"tickets": [["DEMO-1"]]})
        self.assertIn("every ticket is an object", str(ctx.exception))

    def test_the_declared_schema_is_checked_not_believed(self):
        # no claim: read; a claim that is not this reader's: refused
        self.assertEqual(readiness._tickets_from({"tickets": []}), [])
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            readiness._tickets_from({"schema": "bvh.readiness/v2", "tickets": []})
        self.assertIn("bvh.readiness/v2", str(ctx.exception))


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rd-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, document, name="graph.json", cwd=None):
        path = self.tmp / name
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--graph", name],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(cwd or self.tmp))

    def test_a_graph_answers_its_order(self):
        done = self.run_cli({"schema": "bvh.readiness/v1", "tickets": [
            {"key": "DEMO-2", "dependencies": ["DEMO-1"]},
            {"key": "DEMO-1", "dependencies": []}]})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["ready"], ["DEMO-1", "DEMO-2"])

    def test_a_cycle_exits_one_with_its_code(self):
        done = self.run_cli({"tickets": [
            {"key": "DEMO-1", "dependencies": ["DEMO-2"]},
            {"key": "DEMO-2", "dependencies": ["DEMO-1"]}]})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], ifc.SCHEMA_REFUSED)
        self.assertIn("cycle", report["detail"])

    def test_the_entry_point_as_it_ships(self):
        # the shipped CLI, a relative path from the folder the graph sits in,
        # nothing injected: what a governor runs
        here = os.getcwd()
        try:
            done = self.run_cli({"schema": "bvh.readiness/v1", "tickets": [
                {"key": "DEMO-1", "dependencies": []}]}, name="graph.json",
                cwd=self.tmp)
        finally:
            os.chdir(here)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["ready"], ["DEMO-1"])

    def test_every_wrong_graph_shape_exits_one_without_a_traceback(self):
        # the reader refuses all eleven shapes; the shipped CLI is run on one of
        # each kind, since each run is a process (the file's budget)
        chosen = [case for case in Shape.CASES
                  if case[0] in ("not an object", "tickets is an object",
                                 "dependencies is text",
                                 "another schema")]
        self.assertEqual(len(chosen), 4)
        for name, document in chosen:
            with self.subTest(case=name):
                done = self.run_cli(document)
                self.assertEqual(done.returncode, 1, name + done.stdout)
                report = json.loads(done.stdout)
                self.assertIn(report["code"],
                              (ifc.SCHEMA_REFUSED, "inputs_incomplete"), name)
                self.assertNotIn("Traceback", done.stdout + done.stderr, name)

    def test_a_missing_graph_file_refuses(self):
        done = subprocess.run([sys.executable, str(CLI), "--graph", "absent.json"],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "inputs_incomplete")
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
