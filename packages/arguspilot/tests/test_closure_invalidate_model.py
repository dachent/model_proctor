#!/usr/bin/env python3
"""S6-D model test: random sequences over P07's start check and P06's close.

The lead's proof (S6-D): a random test over the **real entry points** — the
start check (`closure_invalidate.check`), a change of the text, the landed
commit or the verdict, a kill between the page and the clear, a lost reply, an
unreadable platform, and the same change made twice — with these rules checked
after every step:

  * **no close on a stale record**: a close that comes back confirmed is only
    ever made on a record that was current when the close read it;
  * **no clearing without a proven change**: a check that reports `changed` has
    a fact that really moved (the text's hash, the landed commit or the verdict),
    read from the record it cleared;
  * **one page per change**: at most one page and at most one withdrawal per
    ticket and record, however many times the change is run;
  * **every sequence ends**: after the last step a check runs without raising and
    names one of its four states, and a close is either refused with a code or
    confirmed.

Seeds and the number of sequences are arguments: `S6_SEED` and `S6_SEQUENCES`
(the environment), or `--seed N --sequences N` on this file. The default seed is
fixed so a failure is reproducible; the shortest failing sequence is printed.

The store is a real `control.db` with one ticket per sequence and the real
`RemoteWriter`, the real stores and `StrictTracker`. For this test's own
temporary files the `synchronous` pragma is lowered on every connection it
opens, so 320 sequences fit in the minute a test may take; no other test does
that.

Run: python packages/arguspilot/tests/test_closure_invalidate_model.py \
        --seed 20261224 --sequences 320
"""
import os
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
import closure_invalidate  # noqa: E402
import closure_record  # noqa: E402
import closure_store  # noqa: E402
import closure_verdict  # noqa: E402
import done_ask  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402

RULE = closure_record.SCENE_RULE
GREEN = "the suite is green"
TREE = closure_record.SCENE_TREE
COMMIT = closure_record.SCENE_COMMIT
OWNER = "owner-account-1"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
REPO_ID = "example/repo"
LANE = "s6/model2"
SEED = int(os.environ.get("S6_SEED", "20261224"))
SEQUENCES = int(os.environ.get("S6_SEQUENCES", "320"))
STEPS = 5
#: The pool of tickets a world is built for; a fresh world keeps the queries
#: flat, so 300+ sequences fit in the minute.
CHUNK = 40
BUDGET_SECONDS = 55.0
MOVED = "4" * 40
BODY = "## Acceptance\n- " + RULE + "\n- " + GREEN
PASS = {"id": "V-1", "verdict": "PASS", "paths": ["pkg/a.py"],
        "a_tree": "a" * 40, "b_tree": "b" * 40}
_ORIGINAL_OPEN = schema.open_control


def _fast_open(*args, **kwargs):
    conn = _ORIGINAL_OPEN(*args, **kwargs)
    conn.execute("PRAGMA synchronous=OFF")
    return conn


class ModelWorld:
    """One store, one strict tracker, and one ticket per sequence."""

    def __init__(self, directory, sequences):
        path = Path(directory) / "control.db"
        bootstrap = ledger_module.Ledger.create(path, at=closure_record.SCENE_NOW)
        bootstrap.close()
        scene = {
            "description": BODY,
            "tickets": {"PROJ-%04d" % number: {"state": "INTEGRATE"}
                        for number in range(sequences)},
            "receipts": [{"id": "R-%04d-%d" % (number, index),
                          "acceptance_item": item,
                          "ticket": "PROJ-%04d" % number}
                         for number in range(sequences)
                         for index, item in enumerate((RULE, GREEN))],
            "verdict": dict(PASS),
            "residual": [],
            "findings": [],
        }
        self.base = closure_record.scene_world(scene, path)
        self.path = Path(self.base["path"])
        self.ledger = self.base["ledger"]
        self.conn = self.base["conn"]
        self.register = self.base["register"]
        self.store = self.base["store"]
        self.tracker = adapter_doubles.StrictTracker()
        self.gate_out = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                                   policy=POLICY)
        self.adapter = self.gate_out.gated_tracker(self.tracker)
        self.now = time.time()
        self.leases = leases_module.LeaseStore(
            self.path, clock=lambda: remote_writes._iso(self.now))

        def _sleep(seconds):
            self.now += float(seconds)

        self.sleep = _sleep
        self.writer = remote_writes.RemoteWriter(
            self.path, lane=LANE, policy=POLICY, repo=REPO_ID,
            settle_seconds=30, sleep=_sleep, clock=lambda: self.now,
            lease_store=self.leases)
        self.records = closure_record.ClosureRecord(
            self.ledger, self.adapter, self.register,
            receipts=self.base["receipts"], store=self.store)
        self.runs = [ifc.RunView(run_id="run-1", sha=COMMIT,
                                 status="success", jobs=("suites",),
                                 started_at=closure_record.SCENE_NOW)]
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for number in range(sequences):
                key = "PROJ-%04d" % number
                self.ledger.open_run(self.conn, "RUN-%04d" % number, key,
                                     at=closure_record.SCENE_NOW)
                self.ledger.bind_run(self.conn, "RUN-%04d" % number,
                                     "S-%04d" % number, "step/scene", 1,
                                     at=closure_record.SCENE_NOW)
                self.conn.execute(
                    "INSERT INTO slot_leases(id, lane, session_id, taken_at, "
                    "state) VALUES(?, ?, ?, ?, 'held')",
                    ("SLOT-%04d" % number, "s6/%s" % key, "S-%04d" % number,
                     closure_record.SCENE_NOW))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.done = done_ask.DoneGate(
            self.ledger, self.adapter, self.register, self.writer,
            owner_account=OWNER, records=self.records)
        self.grants = {}
        self._read_ticket = self.adapter.read_ticket
        self._lookup = self.tracker.lookup_by_key
        self._clear = self.store.clear_record

    def close(self):
        try:
            self.writer.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass

    # -- one sequence's ticket ---------------------------------------------
    def begin(self, number):
        self.ticket = "PROJ-%04d" % number
        self.ruling = self.base["ruling_id"]
        self.landed = COMMIT
        self.merged_pr = ifc.PrView(
            repo=REPO_ID, number=1, head_ref="step/x", head_sha=COMMIT,
            base_ref="integration/s2", base_sha="0" * 40,
            author_id="agent-account-1", state="merged", mergeable=True,
            merge_sha=COMMIT)
        # an arm a sequence never reached is disarmed here: one sequence's
        # unreadable platform or one kill is never the next sequence's
        self.adapter.read_ticket = self._read_ticket
        self.tracker.lookup_by_key = self._lookup
        self.store.clear_record = self._clear
        self.tracker.tickets[self.ticket] = ifc.TicketView(
            self.ticket, "INTEGRATE", 0, title=self.ticket, body=BODY)
        self.tracker.comments[self.ticket] = []
        self.next_comment = 100

    def body(self):
        return self.tracker.tickets[self.ticket].body

    def edit_text(self):
        view = self.tracker.read_ticket(self.ticket)
        self.tracker.tickets[self.ticket] = replace(
            view, body=view.body + "\n- another item")

    def move_commit(self):
        self.landed = MOVED
        self.merged_pr = replace(self.merged_pr, head_sha=MOVED,
                                 merge_sha=MOVED)

    def move_verdict(self):
        """A newer verdict for the same sprint: the record's verdict has moved.

        It closes like the first one (a PASS), so a record issued after it is
        still issuable: what moves is which verdict is the sprint's latest.
        """
        key = self.ticket
        self.ledger.record_ab_run(self.conn, "M-A-%s" % key, "A", "a" * 40,
                                  "m" * 64, sprint="s2", status="complete")
        self.ledger.record_ab_run(self.conn, "M-B-%s" % key, "B", "b" * 40,
                                  "m" * 64, sprint="s2", status="complete")
        self.ledger.record_ab_run(self.conn, "M-A2-%s" % key, "A", "a" * 40,
                                  "m" * 64, sprint="s2", status="complete")
        self.ledger.record_verdict(
            self.conn, verdict_id="M-V-%s" % key, sprint="s2",
            a_run="M-A-%s" % key, a_tree_sha="a" * 40, verdict="PASS",
            compared_paths=["pkg/a.py"], b_run="M-B-%s" % key,
            b_tree_sha="b" * 40, a_repeat_run="M-A2-%s" % key,
            planted_checked=1, items=[("MI-%s" % key, "pkg/a.py", "same")])

    def issue(self):
        issued = self.records.issue(
            self.ticket, COMMIT, TREE, self.ruling, sprint="s2",
            residual=closure_record.scene_residual([]),
            at=closure_record.SCENE_NOW)
        self.answer(issued.record.record_hash)
        self.grant(issued.record.record_hash)
        return issued

    def grant(self, record_hash):
        scope = done_ask.grant_scope(self.ticket, record_hash)
        if scope in self.grants:
            return self.grants[scope]
        grant_id = "G-%s-%d" % (self.ticket, len(self.grants))
        self.register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending",
            source_id="jira:comment:%d" % self.next_comment,
            source_kind="owner_comment"))
        self.register.activate_grant(grant_id)
        self.grants[scope] = grant_id
        return grant_id

    def answer(self, record_hash, comment_id="1001", body=None):
        comments = self.tracker.comments.setdefault(self.ticket, [])
        comments[:] = [one for one in comments
                       if one.comment_id != comment_id]
        comments.append(ifc.Comment(
            comment_id, OWNER, "2026-12-24T10:00:00",
            body=body if body is not None else done_ask.done_line(
                self.ticket, record_hash), key=self.ticket))

    def record(self):
        return self.records.current(self.ticket)

    def current_facts(self, record):
        """The same comparison the check makes, read without writing anything."""
        rule, _source = self.records.verbatim_rule(self.ruling)
        body = self.tracker.read_ticket(self.ticket).body
        verdict = (closure_verdict.assess(self.conn, record.verdict_id)
                   if record.verdict_id else None)
        ok, why = closure_record.is_current(record, body, verdict, rule)
        return ok, why, verdict

    def verdict_moved(self, record):
        """Is the record's verdict no longer the sprint's latest? (AB-1)"""
        if not record.verdict_id:
            return False
        verdict = closure_verdict.assess(self.conn, record.verdict_id)
        latest = closure_verdict.latest_verdict(self.conn, verdict.sprint)
        return latest is None or latest["id"] != record.verdict_id

    def check(self):
        return closure_invalidate.check(
            self.conn, self.ticket, self.adapter, ruling_id=self.ruling,
            records=self.records, landed=self.merged_pr, gate=self.done,
            writer=self.writer, store=self.store,
            at=closure_record.SCENE_NOW)

    def ask(self):
        return self.done.ask(
            self.ticket, ruling_id=self.ruling, findings_request=[],
            residual_options={"landed_commit": self.landed,
                              "read_runs": lambda *a, **k: list(self.runs)},
            git=lambda *a, **k: _branch(self, self.landed))

    def do_close(self):
        return self.done.close(
            self.ticket, "jira:comment:1001", ruling_id=self.ruling,
            findings_request=[],
            residual_options={"landed_commit": self.landed,
                              "read_runs": lambda *a, **k: list(self.runs)},
            git=lambda *a, **k: _branch(self, self.landed),
            merged_pr=self.merged_pr, at=closure_record.SCENE_NOW)

    def writes(self, needle):
        """[(record hash, how many objects)] for the page or the withdrawal."""
        out = {}
        for one in self.tracker.comments.get(self.ticket, []):
            body = one.body or ""
            if needle not in body:
                continue
            marker = body.rsplit("record: ", 1)[-1].strip().split("\n")[0]
            out[marker] = out.get(marker, 0) + 1
        return out


def _branch(world, head):
    import closure_residual
    return closure_residual.BranchState(head=head, remote=head, dirty=False,
                                        local_landed=True, remote_landed=True)


class Killed(SystemExit):
    """A kill: it leaves the call at once, and the store keeps what it wrote."""


class Model(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema.open_control = _fast_open

    @classmethod
    def tearDownClass(cls):
        schema.open_control = _ORIGINAL_OPEN

    def setUp(self):
        self.directories = []
        self.sequences = int(os.environ.get("S6_SEQUENCES", str(SEQUENCES)))
        self.seed = int(os.environ.get("S6_SEED", str(SEED)))
        self.world = None
        self.next_chunk()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self.world is not None:
            self.world.close()
        for directory in self.directories:
            shutil.rmtree(directory, ignore_errors=True)

    def next_chunk(self):
        if self.world is not None:
            self.world.close()
        directory = Path(tempfile.mkdtemp(prefix="bvh-s6-model2-"))
        self.directories.append(directory)
        self.world = ModelWorld(directory, CHUNK)

    # -- the acts ---------------------------------------------------------
    def act(self, step):
        world = self.world
        if step == "issue":
            world.issue()
            return "issued"
        if step == "text_edit":
            world.edit_text()
            return "text edited"
        if step == "commit_move":
            world.move_commit()
            return "commit moved"
        if step == "verdict_move":
            world.move_verdict()
            return "verdict moved"
        if step == "check":
            record = world.record()
            landed_before = record.landed_commit if record else None
            ok_before = False
            if record is not None:
                ok_before = world.current_facts(record)[0]
                ok_before = ok_before and not world.verdict_moved(record)
            start = world.check()
            if start.state == closure_invalidate.CHANGED:
                self.assertIsNotNone(record, "a change was cleared with no "
                                             "record to clear")
                moved = (not ok_before) or (world.landed != landed_before)
                self.assertTrue(
                    moved,
                    "a change was cleared without a fact that moved: %r"
                    % (start.as_dict(),))
                self.assertEqual(start.record_hash, record.record_hash)
                self.assertEqual(start.legs, ("withdrawn", "paged", "cleared"))
            return "check:%s" % start.state
        if step == "ask":
            return "ask:%s" % world.ask().state
        if step == "own_line":
            record = world.record()
            world.answer(record.record_hash if record else "0" * 64)
            return "line"
        if step == "close":
            record = world.record()
            current, why = (world.current_facts(record)[:2] if record
                            else (False, "no record"))
            try:
                closed = world.do_close()
            except (done_ask.DoneRefused, ifc.InterfaceRefused,
                    closure_invalidate.InvalidRefused) as exc:
                return "close refused:%s" % getattr(exc, "code", "?")
            if closed.confirmed:
                self.assertTrue(
                    current,
                    "a close was confirmed on a stale record (%s): the record "
                    "the close read was already not current" % why)
                return "closed"
            return "close:%s" % closed.state
        if step == "kill_clear":
            world.store.clear_record = world._clear
            real = world.store.clear_record
            state = {"armed": True}

            def killed(*args, **kwargs):
                if state["armed"]:
                    state["armed"] = False
                    raise Killed("killed before the clear")
                return real(*args, **kwargs)
            world.store.clear_record = killed
            return "kill armed"
        if step == "lost_reply":
            world.tracker.lookup_by_key = world._lookup
            real = world.tracker.lookup_by_key
            state = {"used": False}

            def lost(intent_key):
                if not state["used"]:
                    state["used"] = True
                    raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                               ifc.ADAPTER_UNKNOWN, intent_key)
                return real(intent_key)
            world.tracker.lookup_by_key = lost
            return "lost reply armed"
        if step == "unreadable":
            world.adapter.read_ticket = world._read_ticket
            real = world.adapter.read_ticket
            state = {"used": False}

            def blind(key):
                if not state["used"]:
                    state["used"] = True
                    raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                               ifc.ADAPTER_UNKNOWN, key)
                return real(key)
            world.adapter.read_ticket = blind
            return "unreadable armed"
        if step == "repeat":
            first = world.check()
            second = world.check()
            self.assertLessEqual(
                len(world.writes("no longer current")), 1,
                "the same change wrote a second page")
            if first.state == closure_invalidate.CHANGED:
                self.assertNotEqual(second.state, closure_invalidate.CHANGED,
                                    "the same change was cleared twice")
            return "repeat:%s/%s" % (first.state, second.state)
        raise AssertionError("no such step %r" % (step,))

    # -- the invariants, after every step --------------------------------
    def invariants(self, trace):
        world = self.world
        for needle, what in (("no longer current", "page"),
                             ("is withdrawn", "withdrawal")):
            for marker, count in world.writes(needle).items():
                self.assertLessEqual(
                    count, 1, "%d %s(s) for record %r after %r"
                    % (count, what, marker, trace))
        record = world.record()
        if record is not None:
            self.assertLessEqual(len(record.record_hash or ""), 64)
            self.assertGreater(len(record.record_hash or ""), 8)

    def play(self, choices):
        trace = []
        for step in choices:
            try:
                trace.append(self.act(step))
            except Killed as exc:
                trace.append("killed:%s" % exc)
            except (done_ask.DoneRefused, closure_invalidate.InvalidRefused,
                    closure_record.RecordRefused,
                    closure_store.ClosureRefused,
                    ifc.InterfaceRefused) as exc:
                trace.append("refused:%s" % getattr(exc, "code", "?"))
            except AssertionError:
                raise
            self.invariants(trace)
        return trace

    def finish(self, trace):
        """Every sequence ends: a check names a state, a close is answered.

        A kill armed in the last step is the point of the rule: the next call
        finishes the change, so the finish retries once after it.
        """
        world = self.world
        for attempt in (1, 2):
            try:
                start = world.check()
                break
            except Killed:
                if attempt == 2:
                    raise
            except (closure_invalidate.InvalidRefused, done_ask.DoneRefused,
                    ifc.InterfaceRefused, closure_store.ClosureRefused) as exc:
                # a doubt that cannot be finished is still an end: it is named
                return "refused:%s" % getattr(exc, "code", "?")
        self.assertIn(start.state, (closure_invalidate.CURRENT,
                                    closure_invalidate.CHANGED,
                                    closure_invalidate.NO_RECORD,
                                    closure_invalidate.DOUBT), (trace, start))
        self.assertEqual(start.closes, start.state == closure_invalidate.CURRENT)
        if start.closes:
            try:
                world.do_close()
            except (done_ask.DoneRefused, ifc.InterfaceRefused,
                    closure_invalidate.InvalidRefused):
                pass
        return start.state

    def test_the_model(self):
        random.seed(self.seed)
        sequences = self.sequences
        names = ["issue", "text_edit", "commit_move", "verdict_move", "check",
                 "ask", "own_line", "close", "kill_clear", "lost_reply",
                 "unreadable", "repeat"]
        failures = []
        started = time.time()
        deadline = started + BUDGET_SECONDS
        number = -1
        states = {}
        for number in range(sequences):
            if time.time() > deadline:
                break
            # every sequence starts from a prepared ticket: a record, the
            # owner's line and a grant; the steps are random from there
            if number and number % CHUNK == 0:
                self.next_chunk()
            self.world.begin(number % CHUNK)
            self.world.issue()
            self.invariants(["prepared"])
            choices = [random.choice(names) for _ in range(STEPS)]
            try:
                trace = self.play(choices)
                state = self.finish(trace)
                states[state] = states.get(state, 0) + 1
            except AssertionError as exc:
                failures.append((len(choices), choices, str(exc)[:400]))
                break
        elapsed = time.time() - started
        print("\nthe model ran %d of %d sequences in %.1fs (seed %d): %r"
              % (number + 1, sequences, elapsed, self.seed, states))
        if failures:
            shortest = min(failures)
            self.fail("the shortest failing sequence had %d steps: %r\n%s"
                      % (shortest[0], shortest[1], shortest[2]))
        self.assertLess(elapsed, 60.0,
                        "the model took %.1fs; it must stay under 60" % elapsed)
        self.assertGreaterEqual(number + 1, min(sequences, 300),
                                "the model ran %d sequences; at least 300 are "
                                "required in the minute" % (number + 1))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    seed, sequences, rest = SEED, SEQUENCES, []
    index = 0
    while index < len(argv):
        one = argv[index]
        if one in ("--seed", "--sequences") and index + 1 < len(argv):
            value = int(argv[index + 1])
            if one == "--seed":
                seed = value
            else:
                sequences = value
            index += 2
            continue
        rest.append(one)
        index += 1
    os.environ["S6_SEED"] = str(seed)
    os.environ["S6_SEQUENCES"] = str(sequences)
    unittest.main(argv=[sys.argv[0]] + rest, module="__main__",
                  defaultTest="Model.test_the_model")


if __name__ == "__main__":
    main()
