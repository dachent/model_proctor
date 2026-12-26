#!/usr/bin/env python3
"""S6-C model test: random action sequences over the real functions (review C9).

Actions: issue, the text edited, ask, the owner's line, another word of the
owner, a word after it, the line edited or deleted, close, **a kill before the
tracker call**, a kill at the tracker call, **time passing the settle window**, a
lost reply, a second ticket's close in between, a grant for another ticket, the
verdict moving, a finding opened, a record cleared.

Every close and every ask reads its residual set through P03's own
`closure_residual.check` over the real store, with the branch and the run reads
handed in as values (K2); no stand-in is used here.

The count, the seeds and the time budget are parameters of the run
(`S6_MODEL_SEQUENCES`, `S6_MODEL_SEEDS`, `S6_MODEL_BUDGET`), so the suite runs
what fits and the full run is one command. After every step these invariants
hold, and **a broken rule is reported before the clock is looked at**:

  * the tracker is DONE only with an unretracted act of the owner for this
    ticket and this record;
  * one grant is one Done, and a Done stands only on a grant of its own ticket;
  * the ledger never runs ahead of the tracker: a DONE in the ledger is a DONE
    on the ticket.

The shortest failing sequence is printed with its steps.

**The store.** One real `control.db` per sequence, copied from one migrated
template: a sequence that shared a store with the last one would start from its
state, and the frozen schema's per-insert guards make one store of thousands of
sequences slower with every step. For this test's own temporary files the
`synchronous` pragma is lowered and the schema is verified once per file rather
than on every open (a close opens the same file several times); the product's
writes keep the shipped pragmas and no other test does either.

Run: python -m unittest discover -s packages/arguspilot/tests -v
Full run: S6_MODEL_SEQUENCES=2000 S6_MODEL_SEEDS=881,882,883 python -m unittest \
         packages.arguspilot.tests.test_model -v
"""
import hashlib
import os
import random
import shutil
import sqlite3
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
import closure_residual  # noqa: E402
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
BRANCH = "step/s6-model"
#: The run's parameters: the suite runs what fits, the full run is one command.
SEQUENCES = int(os.environ.get("S6_MODEL_SEQUENCES") or "200")
SEEDS = tuple(int(one) for one in
              (os.environ.get("S6_MODEL_SEEDS") or "881").split(","))
BUDGET_SECONDS = float(os.environ.get("S6_MODEL_BUDGET") or "40")
#: A hang guard only: a run that overshoots the budget by this much is a fault.
OVERSHOOT_SECONDS = 30.0
STEPS = 7
_ORIGINAL_OPEN = schema.open_control
_VERIFIED_PATHS = set()
_TEMPLATE = {}


def _fast_open(path, create=False, **kwargs):
    """The product's open, verified once per file and cheap after that.

    The store is this test's own: it is made here, only this test writes it, and
    every later open is the same file. The schema is verified on the first open
    and not again — the inspection phase copies the file on every open, and a
    close opens it several times. The pragmas are the product's, with
    `synchronous` lowered as above. No other test does either.
    """
    key = str(Path(path))
    if not create and key in _VERIFIED_PATHS and Path(path).exists():
        conn = sqlite3.connect(key, isolation_level=None,
                               timeout=schema.BUSY_TIMEOUT_MS / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA recursive_triggers=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=%d" % schema.BUSY_TIMEOUT_MS)
        conn.execute("PRAGMA synchronous=OFF")
        return conn
    conn = _ORIGINAL_OPEN(path, create=create, **kwargs)
    _VERIFIED_PATHS.add(key)
    conn.execute("PRAGMA synchronous=OFF")
    return conn


def template_store():
    """One empty migrated `control.db`, made once and copied per sequence."""
    if "path" not in _TEMPLATE:
        directory = Path(tempfile.mkdtemp(prefix="bvh-s6-model-template-"))
        path = directory / "control.db"
        store = ledger_module.Ledger.create(path, at=closure_record.SCENE_NOW)
        store.close()
        _TEMPLATE["directory"] = directory
        _TEMPLATE["path"] = path
    return _TEMPLATE["path"]


class ModelWorld:
    """One store per sequence, one strict tracker, one world at a time."""

    def __init__(self, directory):
        self.root = Path(directory)
        self.path = self.root / "control.db"
        self.now = time.time()
        self.ledger = None
        self.conn = None
        self.writer = None
        self.pooled = set()
        self.grants = {}
        self.closed = {}

    def teardown(self):
        for one in (self.writer, getattr(self, "leases", None)):
            if one is not None:
                try:
                    one.close()
                except Exception:                              # noqa: BLE001
                    pass
        self.writer = None
        self.leases = None
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:                                  # noqa: BLE001
                pass
            self.conn = None
        for suffix in ("", "-wal", "-shm"):
            one = Path(str(self.path) + suffix)
            for attempt in range(5):
                try:
                    one.unlink()
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02)

    def close(self):
        self.teardown()

    @property
    def body(self):
        return "## Acceptance\n- " + RULE + "\n- " + GREEN

    def begin(self, number):
        """A fresh store and one honest starting state for the sequence."""
        self.teardown()
        shutil.copyfile(template_store(), self.path)
        self.now = time.time()
        self.ledger = ledger_module.Ledger.open(self.path)
        self.conn = self.ledger.connection()
        schema.set_incidents_source(self.conn, "control.db")
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.tracker = adapter_doubles.StrictTracker()
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                              policy=POLICY)
        self.adapter = self.gate.gated_tracker(self.tracker)
        self.leases = leases_module.LeaseStore(
            self.path, clock=lambda: remote_writes._iso(self.now))
        self.writer = remote_writes.RemoteWriter(
            self.path, lane=LANE, policy=POLICY, repo=REPO_ID, settle_seconds=30,
            sleep=lambda _seconds: None,
            clock=lambda: self.now, lease_store=self.leases)
        self.records = closure_record.ClosureRecord(
            self.ledger, self.adapter, self.register)
        self.done = done_ask.DoneGate(
            self.ledger, self.adapter, self.register, self.writer,
            owner_account=OWNER, records=self.records)
        # the branch and the run reads are values, handed to P03's check (K2)
        self.branch = closure_residual.BranchState(
            head=COMMIT, remote=COMMIT, dirty=False, local_landed=True,
            remote_landed=True)
        self.runs = [ifc.RunView(run_id="run-1", sha=COMMIT, status="success",
                                 jobs=("suites",),
                                 started_at=closure_record.SCENE_NOW)]
        self.ticket = "PROJ-1%04d" % number
        self.second = "PROJ-2%04d" % number
        self.ruling = "RU-MODEL"
        self.sprint = "s2-%04d" % number
        self.grants = {}
        self.closed = {}
        self.next_comment = 1001
        self.pooled = set()
        self.register.record_ruling(ifc.Ruling(
            ruling_id=self.ruling, kind="owner_rule", text=RULE, text_hash="",
            source_id="jira:comment:1001", author_kind="owner"))
        self.register.record_definitional(ifc.DefinitionalRuling(
            ruling_id=self.ruling, question="q", owner_verbatim=RULE,
            candidates=("a", "b"), measurement_script="scripts/m.py",
            measurement_script_sha256="0" * 64,
            measurement_script_commit=COMMIT))
        self._sprint(number)
        for key in (self.ticket, self.second):
            self.provision(key)
            self.tracker.tickets[key] = ifc.TicketView(key, "INTEGRATE", 0,
                                                       title=key, body=self.body)
        self.merged_pr = ifc.PrView(
            repo=REPO_ID, number=1, head_ref="step/x", head_sha=COMMIT,
            base_ref="integration/s2", base_sha="0" * 40,
            author_id="agent-account-1", state="merged", mergeable=True,
            merge_sha=COMMIT)

    def provision(self, key):
        """One ticket with the rows a close's own reads need (lane, run, branch).

        The rows are the fixture's, not the product's: the ticket, its run, its
        binding to a session and the slot that names its lane, and the two
        receipts the record binds.
        """
        if key in self.pooled:
            return
        self.pooled.add(key)
        session = "S-" + key
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO tickets(key, title, state, branch, "
                "opened_at, updated_at) VALUES(?, ?, 'INTEGRATE', ?, 't', 't')",
                (key, key, BRANCH))
            self.conn.execute(
                "INSERT OR IGNORE INTO runs(id, ticket_key, attempt_no, state, "
                "revision, session_id, created_at) VALUES(?, ?, 1, 'CREATED', "
                "0, ?, 't')", ("RUN-" + key, key, session))
            self.conn.execute(
                "INSERT OR IGNORE INTO slot_leases(id, lane, session_id, "
                "taken_at, state) VALUES(?, ?, ?, 't', 'held')",
                ("SLOT-" + key, "s6/" + key, session))
            receipts = __import__("receipt_store").ReceiptStore(self.ledger)
            for index, item in enumerate((RULE, GREEN)):
                receipts.issue(ifc.Receipt(
                    receipt_id="R-%s-%d" % (key, index),
                    ticket_key=key, acceptance_item=item,
                    assignment_id="A-1", provider_kind="command",
                    provider_id="c-1", origin="trusted_command",
                    input_hash="in", artifact_hash="art",
                    tree_hash=TREE, observed_tree_hash=TREE,
                    terminal_status="passed", verified_tree=TREE,
                    issued_by="governor", issued_at=closure_record.SCENE_NOW))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _sprint(self, number):
        """The sequence's own sprint: three runs and one verdict of its own.

        The two trees are the sequence's own, so a verdict that moved in one
        sequence is never the same two trees as another sequence's (CTL-5).
        """
        run = "M-A-%04d" % number
        other = "M-B-%04d" % number
        repeat = "M-A2-%04d" % number
        a_tree = hashlib.sha256(("a%d" % number).encode("utf-8")).hexdigest()
        b_tree = hashlib.sha256(("b%d" % number).encode("utf-8")).hexdigest()
        for run_id, heading, tree in ((run, "A", a_tree),
                                      (other, "B", b_tree),
                                      (repeat, "A", a_tree)):
            self.ledger.record_ab_run(self.conn, run_id, heading, tree,
                                      "m" * 64, sprint=self.sprint,
                                      status="complete")
        self.ledger.record_verdict(
            self.conn, verdict_id="M-V-%04d" % number, sprint=self.sprint,
            a_run=run, a_tree_sha=a_tree, verdict="PASS",
            compared_paths=["pkg/a.py"], b_run=other, b_tree_sha=b_tree,
            a_repeat_run=repeat, planted_checked=1,
            items=[("M-I-%04d" % number, "pkg/a.py", "same")])

    def options(self):
        """The residual options: the real reads, handed in as values (K2)."""
        return {"landed_commit": COMMIT, "read_runs": lambda: list(self.runs)}

    def read_branch(self, *args, **kwargs):
        return self.branch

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
    def play(self, world, choices, trace):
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
                ticket, COMMIT, TREE, world.ruling, sprint=world.sprint,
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
            return "ask:%s" % world.done.ask(
                ticket, residual_options=world.options(),
                git=world.read_branch).state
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
                residual_options=world.options(), git=world.read_branch,
                merged_pr=world.merged_pr,
                at=closure_record.SCENE_NOW)
            if closed.state in (done_ask.CONFIRMED, done_ask.ALREADY_CLOSED):
                world.closed.setdefault(ticket, set()).add(closed.record_hash)
            return "close:%s" % closed.state
        if name == "second_close":
            closed = world.done.close(
                world.second, "jira:comment:1001", ruling_id=world.ruling,
                residual_options=world.options(), git=world.read_branch,
                merged_pr=world.merged_pr,
                at=closure_record.SCENE_NOW)
            if closed.state in (done_ask.CONFIRMED, done_ask.ALREADY_CLOSED):
                world.closed.setdefault(world.second, set()).add(
                    closed.record_hash)
            return "second close:%s" % closed.state
        if name == "kill_after_call":
            world.tracker.transition = _killer(world.tracker.transition)
            return "kill armed after the call"
        if name == "kill_before_call":
            world.tracker.transition = _killer_before(world.tracker.transition)
            return "kill armed before the call"
        if name == "time_passes":
            world.now += world.writer.settle_seconds + 1
            return "the settle window passed"
        if name == "lost_reply":
            world.tracker.lookup_by_key = _lost(world.tracker.lookup_by_key)
            return "lost reply armed"
        if name == "verdict_moves":
            a_tree = hashlib.sha256(("af%s" % ticket).encode("utf-8")).hexdigest()
            b_tree = hashlib.sha256(("bf%s" % ticket).encode("utf-8")).hexdigest()
            world.ledger.record_ab_run(world.conn, "M-A-%s" % ticket, "A",
                                       a_tree, "m" * 64, sprint=world.sprint,
                                       status="complete")
            world.ledger.record_ab_run(world.conn, "M-B-%s" % ticket, "B",
                                       b_tree, "m" * 64, sprint=world.sprint,
                                       status="complete")
            world.ledger.record_verdict(
                world.conn, verdict_id="M-V-%s" % ticket, sprint=world.sprint,
                a_run="M-A-%s" % ticket, a_tree_sha=a_tree,
                verdict="FAIL", compared_paths=["pkg/a.py"],
                b_run="M-B-%s" % ticket, b_tree_sha=b_tree,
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
        ledger_state = world.ledger.current_state(world.conn, "ticket", ticket)
        tracker_state = world.tracker.read_ticket(ticket).state
        self.assertFalse(
            ledger_state == "DONE" and tracker_state != "DONE",
            "the ledger is DONE and the ticket is not: the ledger never runs "
            "ahead of the tracker: %r" % (trace,))
        if tracker_state != "DONE":
            return
        record = world.records.current(ticket)
        # the grant's scope carries the ask's occurrence (the withdrawn-ask rule):
        # the ticket's own prefix is `done:<ticket>:`
        prefix = "%s:%s:" % (done_ask.SCOPE, ticket)
        mine = [one for scope, one in world.grants.items()
                if scope.startswith(prefix)]
        self.assertTrue(mine, "the tracker is DONE with no grant of this "
                              "ticket's: %r" % (trace,))
        transitions = [one for one in world.tracker.keys.values()
                       if one.kind == "transition"
                       and str(one.remote_id or "").endswith(ticket)]
        self.assertLessEqual(len(transitions), len(mine),
                             "more Dones on the tracker than grants: %r"
                             % (trace,))
        if world.closed.get(ticket) or [
                one for one in world.writer.intents()
                if one.kind == "status_write" and one.ticket_key == ticket]:
            # the Done is this world's: it went out on an act that stood then and
            # a grant of this ticket's — the attempt is in the store, confirmed
            # or still in doubt after a kill — and what happens after it (an
            # edited comment, a cleared record, a newer record) does not undo it
            # (L3)
            return
        self.assertIsNotNone(record, "the tracker is DONE and no record "
                                     "stands: %r" % (trace,))
        acts = owner_lines.acts_of(world.tracker.comments.get(ticket, ()),
                                   author_id=OWNER)
        dones = [one for one in acts if one.kind == "DONE"]
        self.assertTrue(dones, "the tracker is DONE with no owner act and no "
                               "close of this world's: %r" % (trace,))
        self.assertTrue(
            any((one.value or "") == record.record_hash for one in dones),
            "the tracker is DONE on no act for this record: %r" % (trace,))

    def test_two_thousand_sequences(self):
        # the constructive acts carry more weight: a sequence that never issues
        # or never closes tests only the refusal paths (the rest are here at one
        # weight each, and a state they poison is explored as it comes)
        names = (["issue"] * 5 + ["owner_line"] * 4 + ["grant"] * 4
                 + ["close"] * 6 + ["ask"] * 2 + ["second_close"]
                 + ["kill_before_call"] * 2 + ["kill_after_call"] * 2
                 + ["time_passes"] * 2 + ["lost_reply", "owner_word",
                                          "second_word", "line_edited",
                                          "line_deleted", "text_edit",
                                          "grant_other", "verdict_moves",
                                          "finding", "clear"])
        failures = []
        total = 0
        started = time.time()
        for seed in SEEDS:
            random.seed(seed)
            deadline = time.time() + BUDGET_SECONDS
            ran = 0
            for number in range(SEQUENCES):
                if time.time() > deadline:
                    break
                # every sequence starts by issuing the record it is about, so
                # the walk starts where a close can happen; the states before a
                # record are named by their own tests
                choices = ([("issue",)]
                           + [(random.choice(names),) for _ in range(STEPS - 1)])
                self.world.begin(number)
                trace = []
                try:
                    self.play(self.world, choices, trace)
                except AssertionError as exc:
                    failures.append((len(trace), seed, choices, str(exc)[:400]))
                    break
                ran += 1
            total += ran
            print("\nthe model ran %d of %d sequences on seed %d"
                  % (ran, SEQUENCES, seed), flush=True)
        elapsed = time.time() - started
        print("\nthe model ran %d sequences in %.1fs (seeds %s)"
              % (total, elapsed, list(SEEDS)), flush=True)
        self.assertGreater(total, 0, "the model ran no sequence at all")
        # a broken rule is reported before the clock is looked at (L5)
        if failures:
            shortest = min(failures)
            self.fail("the shortest failing sequence had %d steps (seed %d): "
                      "%r\n%s" % (shortest[0], shortest[1], shortest[2],
                                  shortest[3]))
        self.assertLess(elapsed, BUDGET_SECONDS * len(SEEDS)
                        + OVERSHOOT_SECONDS,
                        "the model took %.1fs; it must stay within its budget"
                        % elapsed)


def _killer(function):
    """A transition that records the write and then kills the caller."""
    def killed(*args, **kwargs):
        function(*args, **kwargs)
        raise SystemExit("killed after the tracker was called")
    return killed


def _killer_before(function):
    """A transition that dies before it writes anything, once (L1, L5).

    The intent is already claimed and the store keeps it; the tracker still says
    INTEGRATE. After the one kill the real transition is back, so what the next
    close does is what the product decides.
    """
    state = {"used": False}

    def killed(*args, **kwargs):
        if not state["used"]:
            state["used"] = True
            raise SystemExit("killed before the tracker was called")
        return function(*args, **kwargs)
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
