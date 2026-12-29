#!/usr/bin/env python3
"""S6 P07: record invalidation and the finding inventory (R11, CLO-1/3).

What is proved here, and by which test:

  * `Amend.test_an_amended_item_clears_the_record_and_refuses_done` — an
    acceptance item edited after the record: one `check` clears the record,
    withdraws the ask and sends one page; the close then refuses `record_unissued`
    until a new record is issued (R11, row 5).
  * `Amend.test_the_current_record_twin_closes` — the same ticket with its text
    unchanged: the record still closes, exactly as before.
  * `Amend.test_a_commit_that_moved_is_a_change`,
    `Amend.test_a_verdict_that_moved_is_a_change` — the other two hashes CLO-1
    R24 names, each on its own.
  * `Doubt.test_an_unreadable_text_is_doubt_and_nothing_is_cleared`,
    `Doubt.test_an_unreadable_verdict_is_doubt`,
    `Doubt.test_a_landed_commit_that_was_not_read_is_doubt` — unreadable is
    doubt: nothing is cleared and nothing closes, and the doubt names its leg.
  * `Doubt.test_a_change_with_no_way_to_withdraw_writes_nothing` — the change is
    found and refused `withdraw_not_given`; the record stands and no object is
    written.
  * `Repeat.test_a_kill_between_the_page_and_the_clear_writes_one_page_on_the_retry`
    — the same change finished after a kill: one withdrawal, one page, one clear.
  * `Repeat.test_the_same_change_twice_writes_nothing_more` — after the clear the
    next check is `no_record` and the tracker gains nothing.
  * `Down.test_a_text_changed_while_the_governor_was_down_withdraws_the_ask`
    — R24: the text changed while nothing ran; the first check after the start
    finds it and withdraws the ask.
  * `Findings.test_a_finding_absent_from_the_close_request_refuses_close`,
    `Findings.test_an_open_finding_of_the_runner_holds`,
    `Findings.test_an_unreadable_finding_store_refuses_close_with_counts` — the
    inventory is the store's, never the closer's list (row 6, D4).
  * `Council.test_a_council_finding_closed_with_a_reason_does_not_hold_and_is_listed`
    — row 27: closed with a reason, it does not hold, and the ask lists it.
  * `Sweep.test_one_bad_ticket_does_not_stop_the_others` — a refusal on one
    ticket is a named doubt; the other is still judged (lesson 3).
  * `Shapes.test_a_wrong_shaped_request_is_one_typed_refusal`.
  * `Ordinary.test_the_normal_way` — issue, check, ask with findings, close.

The store, the register, the writer and the tracker are the real ones on a real
`control.db`; the tracker is `core/tests/adapter_doubles.StrictTracker` (the
conformance suite's own double). Fixtures are invented.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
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
import done_ask  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402

RULE = closure_record.SCENE_RULE
GREEN = "the suite is green"
TREE = closure_record.SCENE_TREE
COMMIT = closure_record.SCENE_COMMIT
TICKET = closure_record.SCENE_TICKET
SECOND = "PROJ-8"
OWNER = "owner-account-1"
SOURCE = "jira:comment:1001"
LANE = "s6/p07"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
REPO_ID = "example/repo"
BODY = "## Acceptance\n- " + RULE + "\n- " + GREEN
PASS = {"id": "V-1", "verdict": "PASS", "paths": ["pkg/a.py"],
        "a_tree": "a" * 40, "b_tree": "b" * 40}
PAGE_TEXT = "is no longer current"
WITHDRAW_TEXT = "is withdrawn"


class Refusing:
    """The real adapter, with one read that refuses (an unreadable platform)."""

    def __init__(self, adapter, key=None, code=ifc.ADAPTER_UNKNOWN):
        self._adapter = adapter
        self._key = key
        self._code = code

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    def read_ticket(self, key):
        if self._key is None or key == self._key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       self._code, key)
        return self._adapter.read_ticket(key)


class World:
    """One real store, one real writer, one StrictTracker."""

    def __init__(self, state="INTEGRATE", tickets=None, verdict=None):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p07-"))
        path = self.directory / "control.db"
        self.scene = {
            "description": BODY,
            "tickets": tickets or {TICKET: {"state": state},
                                   SECOND: {"state": state}},
            "receipts": [{"id": "R-1", "acceptance_item": RULE,
                          "ticket": TICKET},
                         {"id": "R-2", "acceptance_item": GREEN,
                          "ticket": TICKET},
                         {"id": "R-3", "acceptance_item": RULE,
                          "ticket": SECOND},
                         {"id": "R-4", "acceptance_item": GREEN,
                          "ticket": SECOND}],
            "verdict": verdict if verdict is not None else dict(PASS),
            "residual": [],
        }
        self.base = closure_record.scene_world(self.scene, path)
        self.path = Path(self.base["path"])
        self.ledger = self.base["ledger"]
        self.conn = self.base["conn"]
        self.register = self.base["register"]
        self.store = self.base["store"]
        self.receipts = self.base["receipts"]
        self.tracker = adapter_doubles.StrictTracker()
        for key, row in self.scene["tickets"].items():
            self.tracker.tickets[key] = ifc.TicketView(
                key, row.get("state") or state, 0, title=key, body=BODY)
        self.tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment("1001", OWNER, "2026-12-20T09:00:00", body="close it",
                        key=TICKET))
        self.gate_out = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                                   policy=POLICY)
        self.adapter = self.gate_out.gated_tracker(self.tracker)
        self.leases = leases_module.LeaseStore(
            self.path, clock=lambda: remote_writes._iso(self.now))
        self.now = __import__("time").time()

        def _sleep(seconds):
            self.now += float(seconds)

        self.writer = remote_writes.RemoteWriter(
            self.path, lane=LANE, policy=POLICY, repo=REPO_ID,
            settle_seconds=30, sleep=_sleep, clock=lambda: self.now,
            lease_store=self.leases)
        self.records = closure_record.ClosureRecord(
            self.ledger, self.adapter, self.register,
            receipts=self.receipts, store=self.store)
        self.runs = [ifc.RunView(run_id="run-1", sha=COMMIT,
                                 status="success", jobs=("suites",),
                                 started_at=closure_record.SCENE_NOW)]
        for index, key in enumerate((TICKET, SECOND)):
            self.conn.execute(
                "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
                "updated_at) VALUES(?, ?, 'INTEGRATE', 't', 't')", (key, key))
            self.ledger.open_run(self.conn, "RUN-S6D-%d" % index, key,
                                 at=closure_record.SCENE_NOW)
            self.ledger.bind_run(self.conn, "RUN-S6D-%d" % index,
                                 "S-%d" % index, "step/scene", 1,
                                 at=closure_record.SCENE_NOW)
            self.conn.execute(
                "INSERT INTO slot_leases(id, lane, session_id, taken_at, state) "
                "VALUES(?, ?, ?, ?, 'held')",
                ("SLOT-S6D-%d" % index, "s6/%s" % key, "S-%d" % index,
                 closure_record.SCENE_NOW))
        self.merged_pr = ifc.PrView(
            repo=REPO_ID, number=1, head_ref="step/x", head_sha=COMMIT,
            base_ref="integration/s2", base_sha="0" * 40,
            author_id="agent-account-1", state="merged", mergeable=True,
            merge_sha=COMMIT)
        self.done = done_ask.DoneGate(
            self.ledger, self.adapter, self.register, self.writer,
            owner_account=OWNER, records=self.records)
        self._granted = 0

    def close(self):
        try:
            self.writer.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass
        shutil.rmtree(self.directory, ignore_errors=True)

    def add_grant(self, ticket=TICKET, record_hash=None):
        record_hash = record_hash or (self.record(ticket).record_hash
                                      if self.record(ticket) else "")
        self._granted += 1
        grant_id = "G-%d" % self._granted
        self.register.record_grant(ifc.Grant(
            grant_id=grant_id,
            scope=done_ask.grant_scope(ticket, record_hash), state="pending",
            source_id=SOURCE, source_kind="owner_comment"))
        self.register.activate_grant(grant_id)
        return grant_id

    def record(self, ticket=TICKET):
        return self.done.record(ticket)

    def issue(self, ticket=TICKET, **overrides):
        values = dict(landed_commit=COMMIT, landed_tree=TREE,
                      ruling_id=self.base["ruling_id"], sprint="s2",
                      residual=closure_record.scene_residual([]),
                      at=closure_record.SCENE_NOW)
        values.update(overrides)
        issued = self.records.issue(ticket, **values)
        self.answer(ticket, issued.record.record_hash)
        self.add_grant(ticket, issued.record.record_hash)
        return issued

    def answer(self, ticket, record_hash, comment_id="1001", body=None):
        comments = self.tracker.comments.setdefault(ticket, [])
        comments[:] = [one for one in comments
                       if one.comment_id != comment_id]
        comments.append(ifc.Comment(
            comment_id, OWNER, "2026-12-20T09:00:00",
            body=body if body is not None else done_ask.done_line(
                ticket, record_hash), key=ticket))

    def ask(self, tickets=TICKET, **overrides):
        values = dict(ruling_id=self.base["ruling_id"],
                      residual_options={"landed_commit": COMMIT,
                                        "read_runs": self.read_runs},
                      git=self.branch)
        values.update(overrides)
        return self.done.ask(tickets, **values)

    def branch(self, *args, **kwargs):
        import closure_residual
        return closure_residual.BranchState(head=COMMIT, remote=COMMIT,
                                            dirty=False, local_landed=True,
                                            remote_landed=True)

    def read_runs(self, *args, **kwargs):
        return list(self.runs)

    def do_close(self, ticket=TICKET, **overrides):
        values = dict(source_id=SOURCE, ruling_id=self.base["ruling_id"],
                      residual_options={"landed_commit": COMMIT,
                                        "read_runs": self.read_runs},
                      git=self.branch, at=closure_record.SCENE_NOW,
                      merged_pr=self.merged_pr)
        values.update(overrides)
        return self.done.close(ticket, **values)

    def check(self, ticket=TICKET, **overrides):
        adapter = overrides.pop("adapter", self.adapter)
        values = dict(ruling_id=self.base["ruling_id"], records=self.records,
                      landed=self.merged_pr, gate=self.done,
                      writer=self.writer, store=self.store,
                      at=closure_record.SCENE_NOW)
        values.update(overrides)
        return closure_invalidate.check(self.conn, ticket, adapter, **values)

    def edit_text(self, ticket=TICKET, extra="\n- another item"):
        view = self.tracker.read_ticket(ticket)
        self.tracker.tickets[ticket] = replace(view, body=view.body + extra)

    def bodies(self, ticket=TICKET, needle=None):
        # the harness's own writes: everything but the owner's `DONE` line
        found = [one.body or "" for one in self.tracker.comments.get(ticket, [])
                 if (one.body or "").strip()
                 and not (one.body or "").startswith("DONE ")]
        return [one for one in found if needle is None or needle in one]


class Base(unittest.TestCase):
    def world(self, **kwargs):
        built = World(**kwargs)
        self.addCleanup(built.close)
        return built

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(self._refusal()) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    @staticmethod
    def _refusal():
        return (done_ask.DoneRefused, closure_invalidate.InvalidRefused)


class Amend(Base):
    def test_an_amended_item_clears_the_record_and_refuses_done(self):
        world = self.world()
        world.issue()
        world.ask(TICKET, findings_request=[])
        world.edit_text()
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CHANGED, start.as_dict())
        self.assertFalse(start.closes)
        self.assertEqual(start.legs, ("withdrawn", "paged", "cleared"))
        self.assertIsNone(world.record())
        self.assertIn("the acceptance text changed", start.why)
        # the ask is withdrawn and one page went out
        self.assertEqual(len(world.bodies(needle=WITHDRAW_TEXT)), 1)
        self.assertEqual(len(world.bodies(needle=PAGE_TEXT)), 1)
        # and Done is refused until a new record proves the ticket again
        refused = self.assertRefused(done_ask.RECORD_UNISSUED, world.do_close)
        self.assertIn("no current closure record", refused.detail)
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_the_ask_s_item_check_and_the_start_check_agree_on_one_changed_item(self):
        # S6-C's ask compares each item's text; this module compares the whole
        # acceptance text through is_current. One amended item: both see it, and
        # neither clears or posts anything before the other has read it.
        world = self.world()
        world.issue()
        view = world.tracker.read_ticket(TICKET)
        world.tracker.tickets[TICKET] = replace(
            view, body=view.body.replace(GREEN, GREEN + " (amended)", 1))
        before = len(world.tracker.comments.get(TICKET, []))
        refused = self.assertRefused(done_ask.RECORD_STALE, world.ask, TICKET,
                                     findings_request=[])
        self.assertIn("is not the text the record was issued for",
                      refused.detail)
        self.assertEqual(len(world.tracker.comments.get(TICKET, [])), before)
        self.assertIsNotNone(world.record())
        # the start check sees the same item, and no withdrawal claims an ask
        # that was never sent
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CHANGED, start.as_dict())
        self.assertIn("the acceptance text changed", start.why)
        self.assertEqual(start.legs, ("no_ask", "paged", "cleared"))
        self.assertEqual(world.bodies(needle=WITHDRAW_TEXT), [])
        self.assertEqual(len(world.bodies(needle=PAGE_TEXT)), 1)
        # the twin: the same ticket, nothing changed, both routes agree again
        twin = self.world()
        twin.issue()
        self.assertTrue(twin.ask(TICKET, findings_request=[]).delivered)
        self.assertEqual(twin.check().state, closure_invalidate.CURRENT)

    def test_the_current_record_twin_closes(self):
        world = self.world()
        world.issue()
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CURRENT, start.as_dict())
        self.assertTrue(start.closes)
        self.assertIsNotNone(world.record())
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")

    def test_a_commit_that_moved_is_a_change(self):
        world = self.world()
        world.issue()
        start = world.check(landed="4" * 40)
        self.assertEqual(start.state, closure_invalidate.CHANGED)
        self.assertIn("the landed commit moved", start.why)
        self.assertIsNone(world.record())
        # the twin: the record's own commit is current
        twin = self.world()
        twin.issue()
        self.assertEqual(twin.check(landed=COMMIT).state,
                         closure_invalidate.CURRENT)

    def test_a_verdict_that_moved_is_a_change(self):
        world = self.world()
        world.issue()
        world.ledger.record_ab_run(world.conn, "V2-A", "A", "a" * 40,
                                   "n" * 64, sprint="s2", status="complete",
                                   at=closure_record.SCENE_NOW)
        world.ledger.record_ab_run(world.conn, "V2-B", "B", "b" * 40,
                                   "n" * 64, sprint="s2", status="complete",
                                   at=closure_record.SCENE_NOW)
        world.ledger.record_verdict(
            world.conn, verdict_id="V-2", sprint="s2", a_run="V2-A",
            a_tree_sha="a" * 40, verdict="FAIL", compared_paths=["pkg/a.py"],
            b_run="V2-B", b_tree_sha="b" * 40, planted_checked=1,
            items=[("I-V2-1", "pkg/a.py", "changed")],
            at=closure_record.SCENE_NOW)
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CHANGED)
        self.assertIn("the verdict moved", start.why)
        self.assertIsNone(world.record())


class Doubt(Base):
    def test_an_unreadable_text_is_doubt_and_nothing_is_cleared(self):
        world = self.world()
        world.issue()
        start = world.check(adapter=Refusing(world.adapter))
        self.assertEqual(start.state, closure_invalidate.DOUBT)
        self.assertEqual(start.code, closure_invalidate.TEXT_UNREADABLE)
        self.assertFalse(start.closes)
        self.assertIsNotNone(world.record())
        self.assertEqual(world.bodies(needle=PAGE_TEXT), [])
        # the close cannot close on a text it cannot read either: the platform's
        # refusal travels, and the record and the tracker are untouched
        blind = done_ask.DoneGate(
            world.ledger, Refusing(world.adapter), world.register, world.writer,
            owner_account=OWNER, records=world.records)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            blind.close(TICKET, SOURCE, ruling_id=world.base["ruling_id"],
                        residual_options={"landed_commit": COMMIT},
                        git=world.branch, merged_pr=world.merged_pr,
                        at=closure_record.SCENE_NOW)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_an_unreadable_verdict_is_doubt(self):
        world = self.world()
        world.store.issue_record(world.conn, TICKET, BODY, COMMIT, 0,
                                 verdict_id="V-404",
                                 items=[("A1", RULE, "R-1", "art")],
                                 at=closure_record.SCENE_NOW)
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.DOUBT)
        self.assertEqual(start.code, closure_invalidate.VERDICT_UNREADABLE)
        self.assertIsNotNone(world.record())

    def test_a_landed_commit_that_was_not_read_is_doubt(self):
        world = self.world()
        world.issue()
        start = world.check(landed=None)
        self.assertEqual(start.state, closure_invalidate.DOUBT)
        self.assertEqual(start.code, closure_invalidate.LANDED_UNREADABLE)
        self.assertIsNotNone(world.record())
        self.assertEqual(world.bodies(needle=PAGE_TEXT), [])

    def test_a_change_with_no_way_to_withdraw_writes_nothing(self):
        world = self.world()
        world.issue()
        world.edit_text()
        before = len(world.tracker.comments.get(TICKET, []))
        self.assertRefused(closure_invalidate.WITHDRAW_NOT_GIVEN, world.check,
                           gate=None)
        self.assertIsNotNone(world.record())
        self.assertEqual(len(world.tracker.comments.get(TICKET, [])), before)


class Repeat(Base):
    def test_a_kill_between_the_page_and_the_clear_writes_one_page_on_the_retry(self):
        world = self.world()
        world.issue()
        world.ask(TICKET, findings_request=[])
        world.edit_text()
        real = world.store.clear_record
        state = {"killed": False}

        def killed(*args, **kwargs):
            state["killed"] = True
            raise SystemExit("killed before the clear")
        world.store.clear_record = killed
        try:
            with self.assertRaises(SystemExit):
                world.check()
        finally:
            world.store.clear_record = real
        self.assertTrue(state["killed"])
        self.assertIsNotNone(world.record())          # nothing was cleared
        self.assertEqual(len(world.bodies(needle=WITHDRAW_TEXT)), 1)
        self.assertEqual(len(world.bodies(needle=PAGE_TEXT)), 1)
        # the retry finishes the change and writes no second object
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CHANGED)
        self.assertIsNone(world.record())
        self.assertEqual(len(world.bodies(needle=WITHDRAW_TEXT)), 1)
        self.assertEqual(len(world.bodies(needle=PAGE_TEXT)), 1)

    def test_a_second_change_before_the_clear_keeps_one_page_per_record(self):
        # the facts move twice before the change is finished (a kill after the
        # page): the retry must send the same objects, so the page and the
        # withdrawal are keyed and written once, and the detail of what moved
        # lives in the clear event, not in the tracker's text
        world = self.world()
        world.issue()
        world.ask(TICKET, findings_request=[])
        world.edit_text(extra="\n- the first amendment")
        real = world.store.clear_record

        def killed(*args, **kwargs):
            raise SystemExit("killed before the clear")
        world.store.clear_record = killed
        try:
            with self.assertRaises(SystemExit):
                world.check()
        finally:
            world.store.clear_record = real
        # the landed commit moves too: the list of what moved is another list
        start = world.check(landed="4" * 40)
        self.assertEqual(start.state, closure_invalidate.CHANGED, start.as_dict())
        self.assertIsNone(world.record())
        self.assertEqual(len(world.bodies(needle=WITHDRAW_TEXT)), 1)
        self.assertEqual(len(world.bodies(needle=PAGE_TEXT)), 1)

    def test_a_lost_reply_then_a_further_change_still_ends_with_one_page(self):
        # the withdrawal's reply is lost (its intent is in doubt, so nothing is
        # cleared), then the facts move once more: the retry under the same key
        # sends the same words, settles the attempt and finishes with one page
        world = self.world()
        world.issue()
        world.ask(TICKET, findings_request=[])
        world.edit_text(extra="\n- the first amendment")
        real = world.tracker.lookup_by_key
        state = {"used": False}

        def lost(intent_key):
            if not state["used"]:
                state["used"] = True
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.ADAPTER_UNKNOWN, intent_key)
            return real(intent_key)
        world.tracker.lookup_by_key = lost
        try:
            with self.assertRaises(closure_invalidate.InvalidRefused) as caught:
                world.check()
        finally:
            world.tracker.lookup_by_key = real
        self.assertEqual(caught.exception.code,
                         closure_invalidate.ASK_NOT_WITHDRAWN)
        self.assertIsNotNone(world.record())
        world.edit_text(extra="\n- the second amendment")
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CHANGED, start.as_dict())
        self.assertIsNone(world.record())
        self.assertEqual(len(world.bodies(needle=WITHDRAW_TEXT)), 1)
        self.assertEqual(len(world.bodies(needle=PAGE_TEXT)), 1)

    def test_the_same_change_twice_writes_nothing_more(self):
        world = self.world()
        world.issue()
        world.edit_text()
        world.check()
        writes = len(world.tracker.comments.get(TICKET, []))
        again = world.check()
        self.assertEqual(again.state, closure_invalidate.NO_RECORD)
        self.assertFalse(again.closes)
        self.assertEqual(len(world.tracker.comments.get(TICKET, [])), writes)


class Down(Base):
    def test_a_text_changed_while_the_governor_was_down_withdraws_the_ask(self):
        # R24: the record was issued, the governor was not running, and the
        # owner edited the acceptance text in between. The first check after the
        # start finds it because the record carries the hash, not a memory.
        world = self.world()
        world.issue()
        record_hash = world.record().record_hash
        self.assertGreater(len(record_hash), 8)
        world.ask(TICKET, findings_request=[])
        world.edit_text(extra="\n- one item the owner added while it was down")
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CHANGED)
        self.assertIsNone(world.record())
        self.assertEqual(len(world.bodies(needle=WITHDRAW_TEXT)), 1)
        self.assertEqual(len(world.bodies(needle=PAGE_TEXT)), 1)


class Findings(Base):
    def open_finding(self, world, finding_id="F-1", source="governor",
                     owner=None):
        return world.store.record_finding(
            world.conn, finding_id, TICKET, source, "a finding",
            owner_ticket=owner, at=closure_record.SCENE_NOW)

    def refusal_of(self, world, request=("F-1",)):
        """The close's own code for a held finding, from either of its two passes."""
        with self.assertRaises(Exception) as caught:
            world.do_close(findings_request=list(request))
        code = getattr(caught.exception, "code", None)
        self.assertIn(code, (closure_invalidate.FINDING_MISSING,
                             done_ask.RESIDUAL_UNOWNED), str(caught.exception))
        return code

    def test_a_finding_absent_from_the_close_request_refuses_close(self):
        world = self.world()
        world.issue()
        self.open_finding(world)
        refused = self.assertRefused(
            closure_invalidate.FINDING_MISSING, closure_invalidate.refuse,
            world.conn, TICKET, [], store=world.store)
        self.assertIn("F-1", refused.detail)
        self.refusal_of(world, [])
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")
        self.assertEqual(world.tracker.keys, {})
        # named in the request, the inventory holds nothing; the closer's own
        # owner rule still refuses, because the finding has no owner ticket
        # (r35: an ownerless finding holds wherever it is asked from)
        self.assertEqual(closure_invalidate.inventory(
            world.conn, TICKET, ["F-1"], store=world.store).absent, ())
        self.refusal_of(world, ["F-1"])

    def test_an_open_finding_of_the_runner_holds(self):
        world = self.world()
        world.issue()
        self.open_finding(world, "F-2", source="runner")
        self.refusal_of(world)

    def test_every_open_source_but_council_holds(self):
        """r31 (13): plan CLO-3 R11 names the runner's or governor's findings --
        review, disproof, CI warning -- and an unknown source holds too."""
        for source in ("review", "disproof", "ci_warning", "somewhere-else"):
            world = self.world()
            world.issue()
            self.open_finding(world, "F-2", source=source)
            self.refusal_of(world)
            self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                        TICKET), "INTEGRATE")
            self.assertEqual(world.tracker.keys, {})

    def test_the_findings_command_holds_every_source_but_council(self):
        world = self.world()
        world.issue()
        self.open_finding(world, "F-2", source="ci_warning")
        found = closure_invalidate.inventory(world.conn, TICKET, [])
        self.assertEqual([one.finding_id for one in found.holding], ["F-2"])
        self.assertEqual([one.finding_id for one in found.absent], ["F-2"])

    def test_only_the_exact_source_council_holds_nothing(self):
        """r33 (3): one spelling -- no trimming, no case folding."""
        world = self.world()
        world.issue()
        self.open_finding(world, "C-2", source="council")
        found = closure_invalidate.inventory(world.conn, TICKET, [])
        self.assertEqual(found.holding, ())
        for source in ("COUNCIL", " council ", "Council", "council "):
            other = self.world()
            other.issue()
            self.open_finding(other, "F-3", source=source)
            self.refusal_of(other)

    def test_an_owned_finding_does_not_hold_while_its_owner_is_open(self):
        """r35 (1): an owned finding of any source stays open and holds nothing
        while its owner is open; when the owner goes DONE it holds again."""
        world = self.world()
        world.issue()
        world.conn.execute("UPDATE tickets SET state='CODING' WHERE key=?",
                           (SECOND,))
        world.conn.commit()
        self.open_finding(world, "F-1", source="review", owner=SECOND)
        found = closure_invalidate.inventory(world.conn, TICKET, [])
        self.assertEqual(found.holding, ())          # open, and it holds nothing
        self.assertEqual([one.finding_id for one in
                          closure_invalidate.inventory(
                              world.conn, TICKET, []).closed], [])
        world.conn.execute("UPDATE tickets SET state='DONE' WHERE key=?",
                           (SECOND,))
        world.conn.commit()
        again = closure_invalidate.inventory(world.conn, TICKET, [])
        self.assertEqual([one.finding_id for one in again.holding], ["F-1"])
        # the close refuses it again -- through the closer's own residual pass,
        # whose owner read is the same function
        with self.assertRaises(Exception) as caught:
            world.do_close(findings_request=["F-9"])
        self.assertIn(getattr(caught.exception, "code", None),
                      (closure_invalidate.FINDING_MISSING,
                       done_ask.RESIDUAL_UNOWNED))

    def test_the_findings_gate_strips_its_ticket(self):
        """r35 (2): `--ticket "PROJ-7 "` is the ticket `PROJ-7`."""
        world = self.world()
        world.issue()
        self.open_finding(world, "F-1", source="review", owner=None)
        found = closure_invalidate.inventory(world.conn, " %s " % TICKET, [])
        self.assertEqual(found.ticket, TICKET)
        self.assertEqual([one.finding_id for one in found.holding], ["F-1"])

    def test_an_unreadable_finding_store_refuses_close_with_counts(self):
        world = self.world()
        world.issue()
        real = world.store.findings
        world.store.findings = lambda *args, **kwargs: closure_store.Reading(
            (), {"found": 3, "read": 0, "failed": 3}, "record_undecodable",
            "three rows did not decode")
        try:
            refused = self.assertRefused(
                closure_invalidate.FINDINGS_UNREADABLE,
                closure_invalidate.refuse, world.conn, TICKET, [], store=world.store)
            self.assertEqual(refused.counts["failed"], 3)
            closed = self.assertRefused(
                done_ask.FINDINGS_UNREADABLE, world.do_close,
                findings_request=[])
            self.assertEqual(closed.counts["failed"], 3)
        finally:
            world.store.findings = real


class Council(Base):
    def test_a_council_finding_closed_with_a_reason_does_not_hold_and_is_listed(self):
        world = self.world()
        world.issue()
        world.store.record_finding(world.conn, "C-1", TICKET, "council",
                                   "the council's finding",
                                   at=closure_record.SCENE_NOW)
        world.store.close_finding(world.conn, "C-1", "lead",
                                  "reads as a duplicate of F-0",
                                  world.store.findings(
                                      world.conn, TICKET).rows[0].revision,
                                  at=closure_record.SCENE_NOW)
        # r35: no other source is closed by a reason, so this one stays open and
        # holds nothing while its owner is open (the rule the node proves)
        world.store.record_finding(world.conn, "F-9", TICKET, "governor",
                                   "the suite was slow", owner_ticket=SECOND,
                                   at=closure_record.SCENE_NOW)
        found = closure_invalidate.inventory(world.conn, TICKET, [],
                                             store=world.store)
        self.assertEqual([one.finding_id for one in found.holding], [])
        self.assertEqual([one.finding_id for one in found.closed], ["C-1"])
        self.assertEqual(found.absent, ())
        # listed in the ask, and the close goes through
        ask = world.ask(TICKET, findings_request=[])
        self.assertTrue(ask.delivered, ask.as_dict())
        body = world.bodies(needle="findings:")[-1]
        self.assertIn("C-1 (council, closed: reads as a duplicate of F-0)", body)
        self.assertNotIn("F-9", body)
        closed = world.do_close(findings_request=[])
        self.assertTrue(closed.confirmed, closed.as_dict())


class Sweep(Base):
    def test_one_bad_ticket_does_not_stop_the_others(self):
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"},
                                    SECOND: {"state": "INTEGRATE"}})
        world.issue(TICKET)
        world.issue(SECOND)
        starts = closure_invalidate.sweep(
            world.conn, [TICKET, SECOND], Refusing(world.adapter, key=SECOND),
            ruling_id=world.base["ruling_id"], records=world.records,
            landed=world.merged_pr, gate=world.done, writer=world.writer,
            at=closure_record.SCENE_NOW)
        by_ticket = {one.ticket: one for one in starts}
        self.assertEqual(by_ticket[TICKET].state, closure_invalidate.CURRENT)
        self.assertEqual(by_ticket[SECOND].state, closure_invalidate.DOUBT)
        self.assertEqual(by_ticket[SECOND].code,
                         closure_invalidate.TEXT_UNREADABLE)


class Shapes(Base):
    def test_a_wrong_shaped_request_is_one_typed_refusal(self):
        world = self.world()
        world.issue()
        self.assertRefused(ifc.ARGUMENT_MISSING, world.check, ticket=None)
        self.assertRefused(ifc.ARGUMENT_MISSING, world.check, ticket=7)
        self.assertRefused(ifc.ARGUMENT_MISSING, world.check, records=None)
        self.assertRefused(closure_invalidate.FINDING_REQUEST_INVALID,
                           closure_invalidate.refuse, world.conn, TICKET, 7,
                           store=world.store)
        self.assertRefused(closure_invalidate.FINDING_REQUEST_INVALID,
                           closure_invalidate.refuse, world.conn, TICKET,
                           ["F-1", ""], store=world.store)
        self.assertRefused(ifc.REQUEST_INVALID, closure_invalidate.sweep,
                           world.conn, 7, world.adapter,
                           ruling_id=world.base["ruling_id"],
                           records=world.records, landed=world.merged_pr)


class Ordinary(Base):
    def test_the_normal_way(self):
        world = self.world()
        issued = world.issue()
        start = world.check()
        self.assertEqual(start.state, closure_invalidate.CURRENT)
        ask = world.ask(TICKET, findings_request=[])
        self.assertTrue(ask.delivered, ask.as_dict())
        closed = world.do_close(findings_request=[])
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(closed.record_hash, issued.record.record_hash)
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")
        self.assertEqual(world.tracker.read_ticket(TICKET).state, "DONE")


class Shipped(unittest.TestCase):
    """The CLI as it ships: a subprocess, relative paths, a real store."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p07-cli-"))
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)

    def scene(self, case):
        (self.directory / "scene.json").write_text(json.dumps({"case": case}),
                                                   encoding="utf-8")
        env = dict(__import__("os").environ, TEMP=str(self.directory),
                   TMP=str(self.directory), TMPDIR=str(self.directory),
                   PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, str(REPO / "packages" / "arguspilot"
                                 / "closure_invalidate.py"),
             "--scene", "scene.json"],
            cwd=str(self.directory), env=env, capture_output=True, text=True,
            timeout=180)

    def test_the_check_runs_from_its_cli(self):
        done = self.scene("check")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["state"], "current")
        changed = self.scene("changed")
        self.assertEqual(changed.returncode, 1, changed.stderr)
        self.assertEqual(json.loads(changed.stdout)["code"],
                         closure_invalidate.WITHDRAW_NOT_GIVEN)
        doubt = self.scene("unreadable")
        self.assertEqual(doubt.returncode, 1, doubt.stderr)
        self.assertEqual(json.loads(doubt.stdout)["code"],
                         closure_invalidate.TEXT_UNREADABLE)
        finding = self.scene("finding")
        self.assertEqual(finding.returncode, 1, finding.stderr)
        self.assertEqual(json.loads(finding.stdout)["code"],
                         closure_invalidate.FINDING_MISSING)
        met = self.scene("finding-met")
        self.assertEqual(met.returncode, 0, met.stderr)

    def test_the_findings_gate_runs_from_its_cli(self):
        # the shipped command line names the close request, so the rule fires
        # there too: no request at all is an empty request, and it refuses
        world = World()
        self.addCleanup(world.close)
        world.issue()
        world.store.record_finding(world.conn, "F-1", TICKET, "governor",
                                   "a finding",
                                   at=closure_record.SCENE_NOW)
        env = dict(__import__("os").environ, TEMP=str(world.directory),
                   TMP=str(world.directory), TMPDIR=str(world.directory),
                   PYTHONIOENCODING="utf-8")
        command = [sys.executable, str(REPO / "packages" / "arguspilot"
                                       / "closure_invalidate.py"),
                   "--db", str(world.path), "--ticket", TICKET, "--findings"]
        refused = subprocess.run(command, cwd=str(world.directory), env=env,
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertEqual(json.loads(refused.stdout)["code"],
                         closure_invalidate.FINDING_MISSING)
        named = subprocess.run(command + ["--request", "F-1"],
                               cwd=str(world.directory), env=env,
                               capture_output=True, text=True, timeout=120)
        self.assertEqual(named.returncode, 0, named.stderr)
        self.assertEqual(json.loads(named.stdout)["holding"], ["F-1"])

    def test_the_findings_gate_holds_a_reviewer_s_finding_from_its_cli(self):
        """r31 (13): the source the runner writes most (`review`) holds too."""
        world = World()
        self.addCleanup(world.close)
        world.issue()
        world.store.record_finding(world.conn, "F-7", TICKET, "review",
                                   "the reviewer's finding",
                                   at=closure_record.SCENE_NOW)
        env = dict(__import__("os").environ, TEMP=str(world.directory),
                   TMP=str(world.directory), TMPDIR=str(world.directory),
                   PYTHONIOENCODING="utf-8")
        command = [sys.executable, str(REPO / "packages" / "arguspilot"
                                       / "closure_invalidate.py"),
                   "--db", str(world.path), "--ticket", TICKET, "--findings"]
        refused = subprocess.run(command, cwd=str(world.directory), env=env,
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        body = json.loads(refused.stdout)
        self.assertEqual(body["code"], closure_invalidate.FINDING_MISSING)
        self.assertIn("F-7", body["detail"])


if __name__ == "__main__":
    unittest.main()
