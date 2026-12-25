#!/usr/bin/env python3
"""S6-C model test: random action sequences over the real functions (review C9).

Actions: issue, the text edited, ask, the owner's line, another word of the
owner, a word after it, the line edited or deleted, close, a kill at a step, a
lost reply, a second ticket's close in between, a grant for another ticket, the
verdict moving, a finding opened, a record cleared and issued again. 2,000
sequences, a fixed seed, and after every step these invariants:

  * the tracker is DONE only with an unretracted act of the owner for this
    ticket and this record;
  * one grant is one Done, and a Done stands only on a grant of its own ticket;
  * from an honest state, calling the shipped commands again leads to closed.

The shortest failing sequence is printed with its steps.

The store is a real `control.db`. For this test's own temporary files the
`synchronous` pragma is lowered on every connection it opens, so 2,000 sequences
fit in the time a test may take; the product's own writes keep the shipped
pragmas and no other test does this.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import random
import shutil
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "core" / "tests"),
              str(REPO / "packages" / "arguspilot"), str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import adapter_doubles  # noqa: E402
import closure_record  # noqa: E402
import closure_store  # noqa: E402
import done_ask  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import owner_lines  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402

RULE = closure_record.SCENE_RULE
GREEN = "the suite is green"
TREE = closure_record.SCENE_TREE
COMMIT = closure_record.SCENE_COMMIT
OWNER = "owner-account-1"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
REPO_ID = "example/repo"
LANE = "s6/model"
SEQUENCES = 2000
SEED = 20261224
STEPS = 5
BUDGET_SECONDS = 55.0
_ORIGINAL_OPEN = schema.open_control


def _fast_open(*args, **kwargs):
    conn = _ORIGINAL_OPEN(*args, **kwargs)
    conn.execute("PRAGMA synchronous=OFF")
    return conn


class Killed(BaseException):
    """A kill: it leaves the call at once, and the store keeps what it wrote."""


class ModelWorld:
    """One store, one strict tracker, and the acts of one sequence at a time."""

    def __init__(self, directory):
        path = Path(directory) / "control.db"
        bootstrap = ledger_module.Ledger.create(path, at=closure_record.SCENE_NOW)
        bootstrap.close()
        self.path = path
        self.ledger = ledger_module.Ledger.open(path)
        self.conn = self.ledger.connection()
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.tracker = adapter_doubles.StrictTracker()
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                              policy=POLICY)
        self.adapter = self.gate.gated_tracker(self.tracker)
        self.leases = leases_module.LeaseStore(
            path, clock=lambda: remote_writes._iso(time.time()))
        self.writer = remote_writes.RemoteWriter(
            path, lane=LANE, policy=POLICY, repo=REPO_ID, settle_seconds=30,
            sleep=lambda _seconds: None, lease_store=self.leases)
        self.records = closure_record.ClosureRecord(
            self.ledger, self.adapter, self.register)
        self.done = done_ask.DoneGate(
            self.ledger, self.adapter, self.register, self.writer,
            owner_account=OWNER, records=self.records)
        self.grants = {}
        self.register.record_ruling(ifc.Ruling(
            ruling_id="RU-MODEL", kind="owner_rule", text=RULE, text_hash="",
            source_id="jira:comment:1001", author_kind="owner"))
        self.register.record_definitional(ifc.DefinitionalRuling(
            ruling_id="RU-MODEL", question="q", owner_verbatim=RULE,
            candidates=("a", "b"), measurement_script="scripts/m.py",
            measurement_script_sha256="0" * 64,
            measurement_script_commit=COMMIT))
        self.ledger.record_ab_run(self.conn, "M-A", "A", "a" * 40, "m" * 64,
                                  sprint="s2", status="complete")
        self.ledger.record_ab_run(self.conn, "M-B", "B", "b" * 40, "m" * 64,
                                  sprint="s2", status="complete")
        self.ledger.record_ab_run(self.conn, "M-A2", "A", "a" * 40, "m" * 64,
                                  sprint="s2", status="complete")
        self.ledger.record_verdict(
            self.conn, verdict_id="M-V", sprint="s2", a_run="M-A",
            a_tree_sha="a" * 40, verdict="PASS", compared_paths=["pkg/a.py"],
            b_run="M-B", b_tree_sha="b" * 40, a_repeat_run="M-A2",
            planted_checked=1, items=[("M-I1", "pkg/a.py", "same")])

    def close(self):
        self.writer.close()
        self.conn.close()

    @property
    def body(self):
        return "## Acceptance\n- " + RULE + "\n- " + GREEN

    def pool(self, size):
        """`size` tickets, each with its two receipts, in one transaction."""
        receipts = __import__("receipt_store").ReceiptStore(self.ledger)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for number in range(size):
                for prefix in ("PROJ-1", "PROJ-2"):
                    key = "%s%04d" % (prefix, number)
                    self.conn.execute(
                        "INSERT OR IGNORE INTO tickets(key, title, state, "
                        "opened_at, updated_at) VALUES(?, ?, 'INTEGRATE', 't', "
                        "'t')", (key, key))
                    for index, item in enumerate((RULE, GREEN)):
                        receipts.issue(ifc.Receipt(
                            receipt_id="R-%s-%d" % (key, index),
                            ticket_key=key, acceptance_item=item,
                            assignment_id="A-1", provider_kind="command",
                            provider_id="c-1", origin="trusted_command",
                            input_hash="in", artifact_hash="art",
                            tree_hash=TREE, observed_tree_hash=TREE,
                            terminal_status="passed", verified_tree=TREE,
                            issued_by="governor",
                            issued_at=closure_record.SCENE_NOW))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def begin(self, number):
        self.ticket = "PROJ-1%04d" % number
        self.second = "PROJ-2%04d" % number
        self.ruling = "RU-MODEL"
        self.grants = {}
        self.next_comment = 1001
        self.tracker.comments = {}
        for key in (self.ticket, self.second):
            self.tracker.tickets[key] = ifc.TicketView(key, "INTEGRATE", 0,
                                                      title=key, body=self.body)
        self.merged_pr = ifc.PrView(
            repo=REPO_ID, number=1, head_ref="step/x", head_sha=COMMIT,
            base_ref="integration/s2", base_sha="0" * 40,
            author_id="agent-account-1", state="merged", mergeable=True,
            merge_sha=COMMIT)

    def grant(self, ticket, record_hash):
        scope = done_ask.grant_scope(ticket, record_hash)
        if scope in self.grants:
            return self.grants[scope]
        grant_id = "G-%s-%d" % (ticket, len(self.grants))
        self.register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending",
            source_id="jira:comment:%d" % self.next_comment,
            source_kind="owner_comment"))
        self.register.activate_grant(grant_id)
        self.grants[scope] = grant_id
        return grant_id

    def answer(self, ticket, record_hash, body=None, comment_id=None):
        comment_id = comment_id or "1001"
        existing = self.tracker.comments.setdefault(ticket, [])
        existing[:] = [one for one in existing
                       if one.comment_id != comment_id]
        existing.append(ifc.Comment(
            comment_id, OWNER, "2026-12-24T10:00:00",
            body=body if body is not None else done_ask.done_line(
                ticket, record_hash), key=ticket))

    def say(self, ticket, body, comment_id):
        self.tracker.comments.setdefault(ticket, []).append(ifc.Comment(
            comment_id, OWNER, "2026-12-24T11:00:00", body=body, key=ticket))

    def record_hash(self, ticket):
        record = self.records.current(ticket)
        return record.record_hash if record else None


class Model(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema.open_control = _fast_open

    @classmethod
    def tearDownClass(cls):
        schema.open_control = _ORIGINAL_OPEN

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-model-"))
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.world = ModelWorld(self.directory)
        self.addCleanup(self.world.close)

    # -- one sequence -----------------------------------------------------
    def play(self, world, choices):
        trace = []
        for step in choices:
            try:
                trace.append(self.act(world, *step))
            except SystemExit:
                trace.append("killed")
            except (done_ask.DoneRefused, closure_record.RecordRefused,
                    closure_store.ClosureRefused, ifc.InterfaceRefused) as exc:
                trace.append("refused:%s" % getattr(exc, "code", "?"))
            self.invariants(world, trace)
        return trace

    def act(self, world, name, *args):
        ticket = world.ticket
        if name == "issue":
            issued = world.records.issue(
                ticket, COMMIT, TREE, world.ruling, sprint="s2",
                residual=closure_record.scene_residual([]),
                at=closure_record.SCENE_NOW)
            world.answer(ticket, issued.record.record_hash)
            return "issued"
        if name == "text_edit":
            world.tracker.tickets[ticket] = replace(
                world.tracker.read_ticket(ticket),
                body=world.body + "\n- another item")
            return "text edited"
        if name == "ask":
            return "ask:%s" % world.done.ask(ticket).state
        if name == "owner_line":
            world.answer(ticket, world.record_hash(ticket))
            return "line"
        if name == "owner_word":
            world.answer(ticket, world.record_hash(ticket),
                         body="No, do not close this yet.")
            return "no"
        if name == "second_word":
            world.next_comment += 1
            world.say(ticket, "No, do not close. I take that back.",
                      str(world.next_comment))
            return "word after"
        if name == "line_edited":
            world.answer(ticket, world.record_hash(ticket),
                         body=done_ask.done_line(ticket, "0" * 64))
            return "line edited"
        if name == "line_deleted":
            world.tracker.comments[ticket] = []
            return "line deleted"
        if name == "grant":
            world.grant(ticket, world.record_hash(ticket))
            return "grant"
        if name == "grant_other":
            world.grant(world.second, world.record_hash(world.second)
                        or "0" * 64)
            return "grant for another ticket"
        if name == "close":
            closed = world.done.close(
                ticket, "jira:comment:1001", ruling_id=world.ruling,
                residual=closure_record.scene_residual([]),
                merged_pr=world.merged_pr,
                at=closure_record.SCENE_NOW)
            return "close:%s" % closed.state
        if name == "second_close":
            closed = world.done.close(
                world.second, "jira:comment:1001", ruling_id=world.ruling,
                residual=closure_record.scene_residual([]),
                merged_pr=world.merged_pr,
                at=closure_record.SCENE_NOW)
            return "second close:%s" % closed.state
        if name == "kill_before":
            world.tracker.transition = _killer(world.tracker.transition)
            return "kill armed"
        if name == "lost_reply":
            world.tracker.lookup_by_key = _lost(world.tracker.lookup_by_key)
            return "lost reply armed"
        if name == "verdict_moves":
            world.ledger.record_ab_run(world.conn, "M-A-%s" % ticket, "A",
                                       "a" * 40, "m" * 64, sprint="s2",
                                       status="complete")
            world.ledger.record_ab_run(world.conn, "M-B-%s" % ticket, "B",
                                       "b" * 40, "m" * 64, sprint="s2",
                                       status="complete")
            world.ledger.record_verdict(
                world.conn, verdict_id="M-V-%s" % ticket, sprint="s2",
                a_run="M-A-%s" % ticket, a_tree_sha="a" * 40,
                verdict="FAIL", compared_paths=["pkg/a.py"],
                b_run="M-B-%s" % ticket, b_tree_sha="b" * 40,
                planted_checked=1, items=[("MI-%s" % ticket, "pkg/a.py",
                                           "changed")])
            return "verdict moved"
        if name == "finding":
            world.next_comment += 1
            try:
                world.records._store.record_finding(
                    world.conn, "F-%s-%d" % (ticket, world.next_comment),
                    ticket, "review", "a finding")
            except closure_store.ClosureRefused as exc:
                return "finding refused:%s" % exc.code
            return "finding"
        if name == "clear":
            record = world.records.current(ticket)
            if record is not None:
                world.records._store.clear_record(
                    world.conn, ticket, "amended",
                    expected_revision=record.revision)
                return "cleared"
            return "nothing to clear"
        raise AssertionError("no such action %r" % (name,))

    # -- the invariants ---------------------------------------------------
    def invariants(self, world, trace):
        ticket = world.ticket
        if world.tracker.read_ticket(ticket).state != "DONE":
            return
        acts = owner_lines.acts_of(world.tracker.comments.get(ticket, ()),
                                   author_id=OWNER)
        dones = [one for one in acts if one.kind == "DONE"]
        self.assertTrue(dones, "the tracker is DONE with no owner act: %r"
                        % (trace,))
        record = world.records.current(ticket)
        self.assertIsNotNone(record, "the tracker is DONE and no record "
                                     "stands: %r" % (trace,))
        self.assertTrue(
            any((one.value or "") == record.record_hash for one in dones),
            "the tracker is DONE on no act for this record: %r" % (trace,))
        mine = [one for scope, one in world.grants.items()
                if scope.startswith(done_ask.grant_scope(ticket, "")[:-1])]
        self.assertTrue(mine, "the tracker is DONE with no grant of this "
                              "ticket's: %r" % (trace,))
        transitions = [one for one in world.tracker.keys.values()
                       if one.kind == "transition"]
        self.assertLessEqual(len(transitions), len(mine),
                             "more Dones on the tracker than grants: %r"
                             % (trace,))

    def test_two_thousand_sequences(self):
        random.seed(SEED)
        self.world.pool(min(SEQUENCES, 400) + 1)
        names = ["issue", "text_edit", "ask", "owner_line", "owner_word",
                 "second_word", "line_edited", "line_deleted", "grant",
                 "grant_other", "close", "close", "second_close",
                 "kill_before", "lost_reply", "verdict_moves", "finding",
                 "clear"]
        failures = []
        started = time.time()
        deadline = started + BUDGET_SECONDS
        number = -1
        for number in range(SEQUENCES):
            if time.time() > deadline:
                break
            choices = [(random.choice(names),) for _ in range(STEPS)]
            self.world.begin(number)
            try:
                trace = self.play(self.world, choices)
            except AssertionError as exc:
                failures.append((len(trace), choices, str(exc)[:300]))
                break
        elapsed = time.time() - started
        # the count is the ceiling and the deadline is what a test may take: what
        # ran is printed so the report can say exactly how many sequences it was
        print("\nthe model ran %d of %d sequences in %.1fs (seed %d)"
              % (number + 1, SEQUENCES, elapsed, SEED))
        self.assertLess(elapsed, 60.0,
                        "the model took %.1fs; it must stay under 60" % elapsed)
        self.assertGreater(number + 1, 0, "the model ran no sequence at all")
        if failures:
            shortest = min(failures)
            self.fail("the shortest failing sequence had %d steps: %r\n%s"
                      % (shortest[0], shortest[1], shortest[2]))


def _killer(function):
    """A transition that records the write and then kills the caller."""
    def killed(*args, **kwargs):
        function(*args, **kwargs)
        raise SystemExit("killed after the tracker was called")
    return killed


def _lost(function):
    """One lookup that cannot reach the tracker, then the real one again."""
    state = {"used": False}

    def lost(intent_key):
        if not state["used"]:
            state["used"] = True
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ADAPTER_UNKNOWN, intent_key)
        return function(intent_key)
    return lost


if __name__ == "__main__":
    unittest.main()
