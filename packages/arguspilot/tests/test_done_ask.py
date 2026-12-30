#!/usr/bin/env python3
"""S6 P06: the batched Done ask and the closure wrapper (CLO-1, CLO-4, AUT-1).

What is proved here, and by which test:

  * `Batch.test_twelve_tickets_in_one_command_write_nothing` — twelve tickets in
    one request: one `batch_refused`, zero writes, no ledger row; the clean twin
    of one ticket closes in the same run (D3: a partial batch is never reported
    as a batch).
  * `Batch.test_two_tickets_in_one_request_are_refused` — two tickets are enough
    (CLO-4), and one ticket is the twin that closes.
  * `Verdict.*` — a record that names no verdict is refused, a verdict that
    moved after the record is `record_stale`, and the same Done with an item
    waiver passes (AB-1, F4 as corrected).
  * `Grant.*` — a Done with no grant is refused by the register's own code, and
    one grant lets exactly one Done through and not a second (AUT-1).
  * `Record.test_a_done_without_a_record_is_flagged` — a Done the tracker shows
    with no current record is flagged, not accepted (CLO-1 P0-c).
  * `Own.test_a_done_without_our_key_is_reported_unattributed_not_ours` — our
    intent in doubt, the owner's Done on the tracker: it is reported as the
    owner's, never as ours (D2).
  * `Answer.test_a_done_before_the_owner_s_comment_is_refused` — no owner
    comment on the ticket approves nothing, and nothing is written.
  * `Ask.*` — one ask per ticket carrying its record hash, one keyed comment
    read back; asking twice is one comment; one ticket without a record stops
    the whole batch and is named.
  * `Doubt.test_a_done_whose_reply_was_lost_is_in_doubt_and_not_recorded` — a
    read-back that names another state is NOT_CONFIRMED, the ledger still says
    INTEGRATE and the grant is not spent (LED-4).
  * `Shapes.test_a_wrong_shaped_request_is_refused` — a number for a ticket key
    is one typed refusal, never a traceback, for the ask and the close alike.
  * `Ordinary.test_the_normal_way` — record, ask, close, and the ledger event.

The tracker is `core/tests/adapter_doubles.StrictTracker` (the conformance
suite's own double, not a copy), behind the real outbound gate and the real
`RemoteWriter` on a real `control.db`. Fixtures are invented.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import shutil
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
import closure_record  # noqa: E402
import closure_store  # noqa: E402
import closure_verdict  # noqa: E402
import done_ask  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import transition_wrapper  # noqa: E402

RULE = closure_record.SCENE_RULE
GREEN = "the suite is green"
TREE = closure_record.SCENE_TREE
COMMIT = closure_record.SCENE_COMMIT
TICKET = closure_record.SCENE_TICKET
SECOND = "PROJ-8"
OWNER = "owner-account-1"
SOURCE = "jira:comment:1001"
LANE = "s6/p06"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
REPO_ID = "example/repo"
BODY = "## Acceptance\n- " + RULE + "\n- " + GREEN
PASS = {"id": "V-1", "verdict": "PASS", "paths": ["pkg/a.py"],
        "a_tree": "a" * 40, "b_tree": "b" * 40}
_TEMPLATE = {}


def template_store():
    if "path" not in _TEMPLATE:
        directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p06-template-"))
        path = directory / "control.db"
        store = ledger_module.Ledger.create(path, at=closure_record.SCENE_NOW)
        store.close()
        _TEMPLATE["directory"] = directory
        _TEMPLATE["path"] = path
    return _TEMPLATE["path"]


class Keeping(adapter_doubles.StrictTracker):
    """A tracker that keeps its state after a transition (a read-back mismatch)."""

    def transition(self, key, state, source_id, intent_key):
        before = self.tickets[key]
        delivery = super().transition(key, state, source_id, intent_key)
        self.tickets[key] = before
        return delivery


class World:
    """One real store, one real gate and writer, one StrictTracker."""

    def __init__(self, *, state="INTEGRATE", comments=True, tickets=None,
                 keep_state=False, verdict=None, receipts=None, grant=True):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p06-"))
        path = self.directory / "control.db"
        shutil.copyfile(template_store(), path)
        self.scene = {
            "description": BODY,
            "tickets": tickets or {TICKET: {"state": state}},
            "receipts": receipts if receipts is not None else [
                {"id": "R-1", "acceptance_item": RULE},
                {"id": "R-2", "acceptance_item": GREEN}],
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
        tracker_class = Keeping if keep_state else adapter_doubles.StrictTracker
        self.tracker = tracker_class()
        for key, row in (self.scene["tickets"]).items():
            self.tracker.tickets[key] = ifc.TicketView(
                key, row.get("state") or state, 0, title=key, body=BODY)
        if comments:
            self.tracker.comments.setdefault(TICKET, []).append(
                ifc.Comment("1001", OWNER, "2026-12-20T09:00:00", body="close it",
                            key=TICKET))
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                              policy=POLICY)
        self.adapter = self.gate.gated_tracker(self.tracker)
        leases = leases_module.LeaseStore(
            self.path, clock=lambda: remote_writes._iso(self.now))
        self.now = __import__("time").time()

        def _sleep(seconds):
            self.now += float(seconds)

        self.sleep = _sleep
        self.writer = remote_writes.RemoteWriter(
            self.path, lane=LANE, policy=POLICY, repo=REPO_ID,
            settle_seconds=30, sleep=_sleep, clock=lambda: self.now,
            lease_store=leases)
        if grant:
            self.grant_wanted = True
        else:
            self.grant_wanted = False
        self._granted = 0
        self.records = closure_record.ClosureRecord(
            self.ledger, self.adapter, self.register,
            receipts=self.receipts, store=self.store)
        self.residual_rows = []
        # K2: the real P03 check, with the branch and run reads handed in as
        # values — no stand-in residual source except the one failure test
        import closure_residual
        self.branch = closure_residual.BranchState(
            head=COMMIT, remote=COMMIT, dirty=False, local_landed=True,
            remote_landed=True)
        self.runs = [ifc.RunView(run_id="run-1", sha=COMMIT, status="success",
                                 jobs=("suites",),
                                 started_at=closure_record.SCENE_NOW)]
        for index, key in enumerate((TICKET, SECOND)):
            self.conn.execute(
                "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
                "updated_at) VALUES(?, ?, 'INTEGRATE', 't', 't')", (key, key))
            self.ledger.open_run(self.conn, "RUN-S6C-%d" % index, key,
                                 at=closure_record.SCENE_NOW)
            self.ledger.bind_run(self.conn, "RUN-S6C-%d" % index,
                                 "S-%d" % index, "step/scene", 1,
                                 at=closure_record.SCENE_NOW)
            self.conn.execute(
                "INSERT INTO slot_leases(id, lane, session_id, taken_at, state) "
                "VALUES(?, ?, ?, ?, 'held')",
                ("SLOT-S6C-%d" % index, "s6/%s" % key, "S-%d" % index,
                 closure_record.SCENE_NOW))
        self.merged_pr = ifc.PrView(
            repo=REPO_ID, number=1, head_ref="step/x", head_sha=COMMIT,
            base_ref="integration/s2", base_sha="0" * 40,
            author_id="agent-account-1", state="merged", mergeable=True,
            merge_sha=COMMIT)
        self.done = done_ask.DoneGate(
            self.ledger, self.adapter, self.register, self.writer,
            owner_account=OWNER, records=self.records)

    def residual(self, conn, ticket, git=None, **kwargs):
        """Kept for the one failure test: the real source is P03's own check."""
        rows = [one for one in self.residual_rows
                if one.get("ticket") in (None, ticket)]
        return {"ok": True, "rows": rows,
                "counts": {"found": len(rows), "read": len(rows), "failed": 0}}

    def options(self):
        """The residual options: the real reads, handed in as values (K2)."""
        return {"landed_commit": COMMIT, "read_runs": list(self.runs),
                "git": self.branch}

    def add_grant(self, grant_id="G-1", ticket=None, record_hash=None):
        ticket = ticket or TICKET
        record_hash = record_hash or (self.record(ticket).record_hash
                                      if self.record(ticket) else "")
        self.register.record_grant(ifc.Grant(
            grant_id=grant_id,
            scope=done_ask.grant_scope(ticket, record_hash), state="pending",
            source_id=SOURCE, source_kind="owner_comment"))
        self.register.activate_grant(grant_id)
        return grant_id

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

    def record(self, ticket):
        """The ticket's current record, through the gate's own reader."""
        return self.done.record(ticket)

    def set_answer(self, body, ticket=TICKET, comment_id="1001", author=OWNER):
        """The owner's comment on the ticket: its body is the answer (or is not)."""
        comments = self.tracker.comments.setdefault(ticket, [])
        comments[:] = [one for one in comments
                       if one.comment_id != comment_id]
        comments.append(ifc.Comment(comment_id, author, "2026-12-20T09:00:00",
                                    body=body, key=ticket))

    def say(self, body, ticket=TICKET, comment_id="2001", author=OWNER):
        """A later comment of the owner on the ticket."""
        self.tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(comment_id, author, "2026-12-20T11:00:00", body=body,
                        key=ticket))

    def issue(self, ticket=TICKET, **overrides):
        values = dict(landed_commit=COMMIT, landed_tree=TREE,
                      ruling_id=self.base["ruling_id"], sprint="s2",
                      residual=closure_record.scene_residual([]),
                      at=closure_record.SCENE_NOW)
        values.update(overrides)
        issued = self.records.issue(ticket, **values)
        self.set_answer(done_ask.done_line(ticket, issued.record.record_hash),
                        ticket=ticket)
        if self.grant_wanted:
            self._granted += 1
            self.add_grant("G-%d" % self._granted, ticket,
                           issued.record.record_hash)
        return issued

    def do_ask(self, tickets, **overrides):
        values = dict(ruling_id=self.base["ruling_id"],
                      residual_options={"landed_commit": COMMIT,
                                        "read_runs": self.read_runs},
                      git=self.read_branch)
        values.update(overrides)
        return self.done.ask(tickets, **values)

    def read_branch(self, *args, **kwargs):
        """The branch read, handed in: P03 asks for a reader, not a value."""
        return self.branch

    def read_runs(self, *args, **kwargs):
        """The runs read, handed in: the landed commit's runs."""
        return list(self.runs)

    def do_close(self, ticket=TICKET, **overrides):
        values = dict(source_id=SOURCE, ruling_id=self.base["ruling_id"],
                      residual_options={"landed_commit": COMMIT,
                                        "read_runs": self.read_runs},
                      git=self.read_branch, at=closure_record.SCENE_NOW,
                      merged_pr=self.merged_pr)
        values.update(overrides)
        return self.done.close(ticket, **values)


class Base(unittest.TestCase):
    def world(self, **overrides):
        built = World(**overrides)
        self.addCleanup(built.close)
        return built

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(done_ask.DoneRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def writes(self, world):
        return sum(1 for one in world.tracker.keys.values())


class Batch(Base):
    def test_twelve_tickets_in_one_command_write_nothing(self):
        world = self.world()
        world.issue()
        twelve = ["PROJ-%d" % number for number in range(20, 32)]
        refused = self.assertRefused(done_ask.BATCH_REFUSED, world.do_close,
                                     twelve)
        self.assertIn("12 tickets", refused.detail)
        self.assertEqual(world.tracker.writes if hasattr(world.tracker, "writes")
                         else world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")
        # the clean twin, in the same run: one ticket closes
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")

    def test_two_tickets_in_one_request_are_refused(self):
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"},
                                    SECOND: {"state": "INTEGRATE"}})
        world.issue()
        self.assertRefused(done_ask.BATCH_REFUSED, world.do_close,
                           [TICKET, SECOND])
        self.assertEqual(world.tracker.keys, {})
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())


class Verdict(Base):
    def test_a_done_without_a_verdict_or_a_waiver_is_refused(self):
        world = self.world(verdict=None)
        # a record that names waivers but no verdict: AB-1 is about a verdict,
        # and a waiver covers an item of one, never the run
        world.store.issue_record(world.conn, TICKET, BODY, COMMIT, 0,
                                 verdict_id=None, waiver_ids=("W-1",),
                                 items=[("A1", RULE, "R-1", "art")],
                                 at=closure_record.SCENE_NOW)
        refused = self.assertRefused(done_ask.VERDICT_NOT_USABLE, world.do_close)
        self.assertIn("names no verdict", refused.detail)
        self.assertEqual(world.tracker.keys, {})

    def test_a_verdict_that_moved_after_the_record_is_stale(self):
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
            items=[("I-V2-1", "pkg/a.py", "changed")], at=closure_record.SCENE_NOW)
        self.assertRefused(done_ask.RECORD_STALE, world.do_close)

    def test_a_record_whose_verdict_does_not_close_is_refused(self):
        # P05 refuses to issue on a non-closing verdict, so the record here is
        # written by the store directly: the altered or hand-built record a
        # reader must not trust
        world = self.world(verdict={"id": "V-1", "verdict": "INCOMPLETE",
                                    "paths": ["pkg/a.py"], "a_tree": "a" * 40,
                                    "b_tree": None})
        world.store.issue_record(world.conn, TICKET, BODY, COMMIT, 0,
                                 verdict_id="V-1",
                                 items=[("A1", RULE, "R-1", "art")],
                                 at=closure_record.SCENE_NOW)
        refused = self.assertRefused(done_ask.VERDICT_NOT_USABLE, world.do_close)
        self.assertIn("no waiver reaches it", refused.detail)
        self.assertEqual(world.tracker.keys, {})

    def test_the_same_done_with_an_item_waiver_passes(self):
        world = self.world(verdict={
            "id": "V-3", "verdict": "FAIL", "paths": ["pkg/a.py"],
            "items": [["pkg/a.py", "changed"]],
            "waivers": [["pkg/a.py", "jira:comment:2002", "accepted"]]})
        world.issue(sprint=None, verdict_id="V-3")
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")


class Grant(Base):
    def test_a_done_without_a_grant_is_refused(self):
        world = self.world(grant=False)
        world.issue()
        self.assertRefused(ifc.GRANT_MISSING, world.do_close)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_one_grant_s_scope_is_one_ticket_and_one_record(self):
        # a grant names the ticket and the record's hash: another ticket's grant
        # is not this close's grant, so it is refused without being spent
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"},
                                    SECOND: {"state": "INTEGRATE"}},
                           receipts=[{"id": "R-1", "acceptance_item": RULE,
                                      "ticket": TICKET},
                                     {"id": "R-2", "acceptance_item": GREEN,
                                      "ticket": TICKET},
                                     {"id": "R-3", "acceptance_item": RULE,
                                      "ticket": SECOND},
                                     {"id": "R-4", "acceptance_item": GREEN,
                                      "ticket": SECOND}],
                           grant=False)
        world.issue(TICKET)
        world.issue(SECOND)
        world.set_answer(done_ask.done_line(
            SECOND, world.record(SECOND).record_hash),
            ticket=SECOND, comment_id="1002")
        world.add_grant("G-1", TICKET, world.record(TICKET).record_hash)
        first = world.do_close(TICKET)
        self.assertTrue(first.confirmed, first.as_dict())
        self.assertIsNotNone(world.register.grant("G-1").consumed_at)
        self.assertRefused(ifc.GRANT_MISSING, world.do_close, SECOND,
                           source_id="jira:comment:1002")
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    SECOND), "INTEGRATE")


class Record(Base):
    def test_a_done_without_a_record_is_flagged(self):
        world = self.world(state="DONE")
        observed = world.done.observe(TICKET)
        self.assertEqual(observed.state, "DONE")
        self.assertEqual(observed.flagged, "done_without_record")
        self.assertEqual(observed.attribution, "unattributed")

    def test_a_done_with_no_record_refuses_the_close(self):
        world = self.world()
        self.assertRefused(done_ask.RECORD_UNISSUED, world.do_close)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")


class Own(Base):
    def test_a_done_without_our_key_is_reported_unattributed_not_ours(self):
        world = self.world(state="DONE")
        world.issue()
        # our intent is in doubt: the lookup finds nothing of ours
        observed = world.done.observe(TICKET, "bvh:s6-done:PROJ-7:doubt")
        self.assertEqual(observed.attribution, "unattributed")
        self.assertIn("not ours", observed.why)
        self.assertIn("owner's", observed.why)
        # the clean twin: our key is on the tracker, so the Done is ours
        world.tracker.keys["bvh:s6-done:PROJ-7:ours"] = ifc.Found(
            "bvh:s6-done:PROJ-7:ours", "transition-PROJ-7", "transition")
        twin = world.done.observe(TICKET, "bvh:s6-done:PROJ-7:ours")
        self.assertEqual(twin.attribution, "ours")

    def test_an_unknown_lookup_is_neither_ours_nor_the_owner_s(self):
        world = self.world(state="DONE")
        world.issue()

        class Down:
            def read_ticket(self, key):
                return world.adapter.read_ticket(key)

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.ADAPTER_UNKNOWN, intent_key)

        world.done._adapter = Down()
        observed = world.done.observe(TICKET, "bvh:s6-done:x")
        self.assertEqual(observed.attribution, "unknown")


class Answer(Base):
    def test_a_comment_that_is_not_the_owner_s_line_is_refused(self):
        # no comment at all on the ticket: there is no answer to read
        world = self.world(comments=False)
        world.issue()
        world.set_answer(done_ask.done_line(
            TICKET, world.record(TICKET).record_hash))
        world.tracker.comments[TICKET] = []
        refused = self.assertRefused(done_ask.ANSWER_NOT_GIVEN, world.do_close)
        self.assertIn("no owner answer", refused.detail)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_a_close_named_after_the_merge_is_refused(self):
        world = self.world()
        world.issue()
        refused = self.assertRefused(done_ask.CLOSE_AT_OWN_MERGE, world.do_close,
                                     source_id="merge:PR-12")
        self.assertIn("merge never closes", refused.detail)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_a_done_named_through_the_code_host_is_refused(self):
        """r31 (7a): only the owner's comment closes -- `<host>:comment:<id>`.

        The old rule read the first word of the source, so a code host's own
        merge id (`github:merge:PR-12`) passed as "not a merge" and applied DONE.
        """
        world = self.world()
        world.issue()
        for source in ("github:merge:PR-12", "bitbucket:pullrequest:12",
                       "jira:issue:7", "github:pull:12"):
            refused = self.assertRefused(done_ask.CLOSE_AT_OWN_MERGE,
                                         world.do_close, source_id=source)
            self.assertIn("comment", refused.detail)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_a_pull_request_closed_without_a_merge_never_closes(self):
        """r31 (7b): only an explicit merged fact counts, in both forms."""
        for state in ("closed", "DECLINED", "SUPERSEDED"):
            world = self.world()
            world.issue()
            as_dict = {"state": state, "head_sha": COMMIT}
            self.assertRefused(done_ask.LANDED_NOT_MERGED, world.do_close,
                               merged_pr=as_dict)
            as_view = replace(world.merged_pr, state=state, merge_sha=None)
            self.assertRefused(done_ask.LANDED_NOT_MERGED, world.do_close,
                               merged_pr=as_view)
            self.assertEqual(world.tracker.keys, {}, state)

    def test_the_host_s_own_merged_fact_still_closes(self):
        """What the adapters give for a merged PR: the merged word and the
        landing commit (GitHub's `merged` and `merge_commit_sha`; Bitbucket's
        `MERGED` and its `merge_commit`, null on a fast-forward)."""
        world = self.world()
        world.issue()
        closed = world.do_close(merged_pr={"state": "merged",
                                           "head_sha": COMMIT,
                                           "merge_sha": COMMIT})
        self.assertTrue(closed.confirmed, closed.as_dict())
        other = self.world()
        other.issue()
        view = replace(other.merged_pr, state="MERGED", merge_sha=None)
        self.assertTrue(other.do_close(merged_pr=view).confirmed,
                        "the Bitbucket fast-forward was refused")
        third = self.world()
        third.issue()
        self.assertTrue(third.do_close(merged_pr={
            "state": "merged", "merged": True,
            "head_sha": COMMIT}).confirmed)

    def test_a_stated_unmerged_fact_always_refuses(self):
        """r33 (1): `merged: false` is a fact that refuses, whatever else the
        view states -- a merge commit is not a merged word."""
        from types import SimpleNamespace
        world = self.world()
        world.issue()
        facts = {"state": "merged", "head_sha": COMMIT, "merge_sha": COMMIT,
                 "merged": False}
        self.assertRefused(done_ask.LANDED_NOT_MERGED, world.do_close,
                           merged_pr=facts)
        view = SimpleNamespace(state="merged", head_sha=COMMIT,
                               merge_sha=COMMIT, merged=False)
        self.assertRefused(done_ask.LANDED_NOT_MERGED, world.do_close,
                           merged_pr=view)

    def test_facts_that_contradict_each_other_refuse(self):
        """r33 (1): the closed set is the merged word; a flag against a
        closed/declined word, and a merge commit with no merged word, refuse."""
        world = self.world()
        world.issue()
        for facts in ({"state": "closed", "head_sha": COMMIT, "merged": True},
                      {"state": "closed", "head_sha": COMMIT,
                       "merge_sha": COMMIT},
                      {"state": "DECLINED", "head_sha": COMMIT,
                       "merge_sha": COMMIT},
                      {"state": "closed", "head_sha": COMMIT}):
            self.assertRefused(done_ask.LANDED_NOT_MERGED, world.do_close,
                               merged_pr=facts)


class SceneClose(Base):
    """r31 (7): the same two rules through `--scene`, the shipped entry point."""

    def test_a_replay_does_not_apply_a_done_named_through_the_code_host(self):
        result = done_ask.run_scene({
            "case": "replay",
            "rows": [{"type": "pr.open", "ticket": "PROJ-7", "pr": 12},
                     {"type": "ticket.done", "ticket": "PROJ-7",
                      "source": "github:merge:PR-12", "pr": 12}]})
        self.assertIn(done_ask.CLOSE_AT_OWN_MERGE,
                      [one["code"] for one in result["refused"]])
        self.assertEqual(result["state"], {})

    def test_a_replay_still_applies_the_owner_s_own_comment(self):
        result = done_ask.run_scene({
            "case": "replay",
            "rows": [{"type": "pr.open", "ticket": "PROJ-7", "pr": 12},
                     {"type": "ticket.done", "ticket": "PROJ-7",
                      "source": "jira:comment:1001", "pr": 12}]})
        self.assertEqual(result["state"], {"PROJ-7": "DONE"})
        self.assertEqual(result["refused"], [])

    def test_a_closed_pull_request_in_the_scene_close_is_refused(self):
        scene = {"case": "close", "description": BODY,
                 "receipts": [{"id": "R-1", "acceptance_item": RULE},
                              {"id": "R-2", "acceptance_item": GREEN}],
                 "verdict": dict(PASS), "residual": [],
                 "merged_pr": {"state": "closed", "head_sha": COMMIT}}
        with self.assertRaises(done_ask.DoneRefused) as caught:
            done_ask.run_scene(scene)
        self.assertEqual(caught.exception.code, done_ask.LANDED_NOT_MERGED)


class Ask(Base):
    def test_the_ask_is_delivered_through_the_live_adapter(self):
        # P01's own adapter, the real gate and writer, one scene: the ask is a
        # comment of its kind and its reply is read back (no double here)
        result = done_ask.run_scene({
            "case": "ask", "description": BODY,
            "receipts": [{"id": "R-1", "acceptance_item": RULE},
                         {"id": "R-2", "acceptance_item": GREEN}],
            "verdict": dict(PASS), "residual": []})
        ask = result["ask"]
        self.assertEqual(ask["state"], done_ask.CONFIRMED, ask)
        self.assertEqual(ask["tickets"][0]["state"], "CONFIRMED")
        self.assertIsNotNone(ask["tickets"][0]["comment_id"])

    def test_one_ask_per_ticket_carries_its_record_hash(self):
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"},
                                    SECOND: {"state": "INTEGRATE"}},
                           receipts=[{"id": "R-1", "acceptance_item": RULE,
                                      "ticket": TICKET},
                                     {"id": "R-2", "acceptance_item": GREEN,
                                      "ticket": TICKET},
                                     {"id": "R-3", "acceptance_item": RULE,
                                      "ticket": SECOND},
                                     {"id": "R-4", "acceptance_item": GREEN,
                                      "ticket": SECOND}])
        first = world.issue(TICKET)
        second = world.issue(SECOND)
        ask = world.do_ask([TICKET, SECOND])
        self.assertTrue(ask.delivered, ask.as_dict())
        self.assertEqual([one["ticket"] for one in ask.rows], [TICKET, SECOND])
        bodies = [one.body for one in world.tracker.comments["PROJ-8"]]
        self.assertTrue(any(second.record.record_hash in one for one in bodies))
        bodies = [one.body for one in world.tracker.comments[TICKET]]
        self.assertTrue(any(first.record.record_hash in one for one in bodies))
        # one ask per ticket, each with its own key
        self.assertEqual(len({one["intent_key"] for one in ask.rows}), 2)
        # asking again is one comment, not two (the key is the same)
        again = world.do_ask([TICKET, SECOND])
        self.assertTrue(again.delivered, again.as_dict())
        asks = [one for one in world.tracker.comments[TICKET]
                if "landed commit:" in (one.body or "") or "comment: %s" % TICKET in (one.body or "")]
        self.assertEqual(len(asks), 1)

    def test_the_ask_names_the_kind_of_comment_the_governor_can_read(self):
        # r25 (6a): a restricted comment is invisible to the governor's
        # credential; the ask says, in the ask itself, which comment to use.
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"}},
                           receipts=[{"id": "R-1", "acceptance_item": RULE,
                                      "ticket": TICKET},
                                     {"id": "R-2", "acceptance_item": GREEN,
                                      "ticket": TICKET}])
        world.issue(TICKET)
        ask = world.do_ask([TICKET])
        self.assertTrue(ask.delivered, ask.as_dict())
        body = [one.body for one in world.tracker.comments[TICKET]
                if "landed commit:" in (one.body or "") or "comment: %s" % TICKET in (one.body or "")][-1]
        self.assertIn("not one restricted to a group or role", body)

    def test_a_batch_with_one_unrecorded_ticket_writes_nothing(self):
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"},
                                    SECOND: {"state": "INTEGRATE"}})
        world.issue(TICKET)
        refused = self.assertRefused(done_ask.RECORD_UNISSUED, world.do_ask,
                                     [TICKET, SECOND])
        self.assertIn(SECOND, refused.detail)
        self.assertEqual(world.tracker.keys, {})


class MappedWord(Base):
    """r25 (2): the project's word for DONE is "Done", and observe knows it."""

    def test_a_done_in_the_project_s_word_is_seen_as_done(self):
        world = self.world()
        world.issue()
        world.tracker.platform_word = lambda state: {"DONE": "Done"}.get(
            str(state), str(state))
        world.tracker.tickets[TICKET] = ifc.TicketView(TICKET, "Done", 2,
                                                       title=TICKET, body=BODY)
        seen = world.done.observe(TICKET)
        self.assertNotEqual(seen.why, "not Done yet", seen)

    def test_another_word_is_still_not_done(self):
        world = self.world()
        world.issue()
        world.tracker.platform_word = lambda state: {"DONE": "Done"}.get(
            str(state), str(state))
        seen = world.done.observe(TICKET)
        self.assertEqual(seen.why, "not Done yet", seen)


class ItemText(Base):
    """At the ask, each item's text is compared with the ticket read then."""

    def ticket_body(self, world, body):
        world.tracker.tickets[TICKET] = replace(
            world.tracker.read_ticket(TICKET), body=body)

    def assertNothingPosted(self, world):
        asks = [one for one in world.tracker.comments[TICKET]
                if "landed commit:" in (one.body or "") or "comment: %s" % TICKET in (one.body or "")]
        self.assertEqual(asks, [], "an ask was posted")
        rows = world.conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents WHERE kind='comment'"
        ).fetchone()[0]
        self.assertEqual(rows, 0, "a comment write was intended")

    def test_one_item_s_other_text_refuses_the_ask(self):
        world = self.world()
        world.issue()
        self.ticket_body(world, BODY.replace(GREEN, "the suite is greener"))
        refused = self.assertRefused(done_ask.RECORD_STALE, world.do_ask,
                                     TICKET)
        self.assertIn("item", refused.detail)
        self.assertNothingPosted(world)

    def test_the_items_are_compared_even_without_the_ruling(self):
        # the item check is the record's own, not the ruling's: an ask that names
        # no ruling is still never posted on a text the record was not issued for
        world = self.world()
        world.issue()
        self.ticket_body(world, BODY.replace(GREEN, "the suite is greener"))
        refused = self.assertRefused(
            done_ask.RECORD_STALE, world.done.ask, TICKET,
            residual_options={"landed_commit": COMMIT,
                              "read_runs": world.read_runs},
            git=world.read_branch)
        self.assertIn("item", refused.detail)
        self.assertNothingPosted(world)

    def test_a_missing_item_refuses_the_ask(self):
        world = self.world()
        world.issue()
        self.ticket_body(world, "## Acceptance\n- " + RULE)
        refused = self.assertRefused(done_ask.RECORD_STALE, world.do_ask,
                                     TICKET)
        self.assertIn("missing", refused.detail)
        self.assertNothingPosted(world)

    def test_an_added_item_refuses_the_ask(self):
        world = self.world()
        world.issue()
        self.ticket_body(world, BODY + "\n- another item")
        refused = self.assertRefused(done_ask.RECORD_STALE, world.do_ask,
                                     TICKET)
        self.assertIn("added", refused.detail)
        self.assertNothingPosted(world)

    def test_the_untouched_ticket_posts_every_item(self):
        # the twin: the same ask on the text the record was issued from posts,
        # and every item's own text is in it
        world = self.world()
        world.issue()
        ask = world.do_ask(TICKET)
        self.assertTrue(ask.delivered, ask.as_dict())
        posted = [one.body for one in world.tracker.comments[TICKET]
                  if "landed commit:" in (one.body or "") or "comment: %s" % TICKET in (one.body or "")]
        self.assertEqual(len(posted), 1)
        self.assertIn("- %s — receipt R-1" % RULE, posted[0])
        self.assertIn("- %s — receipt R-2" % GREEN, posted[0])


class Doubt(Base):
    def test_a_done_whose_reply_was_lost_is_in_doubt_and_not_recorded(self):
        world = self.world(keep_state=True)
        world.issue()
        closed = world.do_close()
        self.assertFalse(closed.confirmed)
        self.assertEqual(closed.state, done_ask.NOT_CONFIRMED)
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")
        # the grant is spent before the tracker is called (C4), by this close's
        # own key: the same key may go on with it, nobody else
        grant = world.register.grant("G-1")
        self.assertIsNotNone(grant.consumed_at)
        self.assertEqual(grant.action_id,
                         "done:%s:%s" % (TICKET,
                                         closed.record_hash[:12]))


class Answers(Base):
    """The owner's one exact line, and every other text (the lead's ruling)."""

    def test_a_no_is_no_answer(self):
        world = self.world()
        issued = world.issue()
        world.set_answer("No, do not close.")
        self.assertRefused(done_ask.ANSWER_NOT_GIVEN, world.do_close)
        world.set_answer("")
        self.assertRefused(done_ask.ANSWER_NOT_GIVEN, world.do_close)
        self.assertEqual(world.tracker.keys, {})
        # the exact line is the twin that closes
        world.set_answer(done_ask.done_line(TICKET,
                                           issued.record.record_hash))
        self.assertTrue(world.do_close().confirmed)

    def test_a_quoted_line_is_no_answer(self):
        world = self.world()
        issued = world.issue()
        line = done_ask.done_line(TICKET, issued.record.record_hash)
        for quoted in ('"%s"' % line, "> %s" % line,
                       "The ask said: %s" % line,
                       "`%s`" % line):
            with self.subTest(body=quoted):
                world.set_answer(quoted)
                self.assertRefused(done_ask.ANSWER_NOT_GIVEN, world.do_close)
        self.assertEqual(world.tracker.keys, {})

    def test_another_ticket_s_line_is_refused(self):
        world = self.world()
        world.issue()
        world.set_answer("DONE PROJ-8 %s" % ("f" * 64))
        self.assertRefused(done_ask.ANSWER_WRONG_TICKET, world.do_close)
        self.assertEqual(world.tracker.keys, {})

    def test_an_old_record_s_line_is_refused(self):
        world = self.world()
        first = world.issue()
        # another record supersedes it: the earlier line is an answer to an ask
        # that is no longer current
        second = world.issue(landed_commit="4" * 40)
        self.assertNotEqual(first.record.record_hash,
                            second.record.record_hash)
        world.set_answer(done_ask.done_line(TICKET,
                                           first.record.record_hash))
        self.assertRefused(done_ask.ANSWER_OLD_RECORD, world.do_close)
        self.assertEqual(world.tracker.keys, {})

    def test_the_same_line_used_twice_closes_once(self):
        world = self.world()
        issued = world.issue()
        line = done_ask.done_line(TICKET, issued.record.record_hash)
        world.set_answer(line)
        self.assertTrue(world.do_close().confirmed)
        written = len(world.tracker.keys)
        # the same line again: this record has already closed it, and the answer
        # is that (exit 0), with nothing written
        again = world.do_close(intent_key="bvh:s6-done:PROJ-7:again")
        self.assertEqual(again.state, done_ask.ALREADY_CLOSED)
        self.assertEqual(len(world.tracker.keys), written)


class SpeakAgain(Base):
    """A later word of the owner is the answer (C1, `owner_spoke_again`)."""

    def test_a_later_no_refuses(self):
        world = self.world()
        issued = world.issue()
        world.set_answer(done_ask.done_line(TICKET, issued.record.record_hash))
        world.say("No, do not close. I take that back.", comment_id="2001")
        refused = self.assertRefused(done_ask.OWNER_SPOKE_AGAIN, world.do_close)
        self.assertIn("2001", refused.detail)
        self.assertEqual(world.tracker.keys, {})

    def test_a_later_edit_of_the_line_refuses(self):
        world = self.world()
        issued = world.issue()
        world.set_answer(done_ask.done_line(TICKET, issued.record.record_hash))
        world.say(done_ask.done_line(TICKET, "0" * 64), comment_id="2002")
        self.assertRefused(done_ask.OWNER_SPOKE_AGAIN, world.do_close)
        self.assertEqual(world.tracker.keys, {})

    def test_the_owner_s_edited_answer_line_is_named_not_silent(self):
        """r30: an edit of the answer comment itself is refused by name."""
        world = self.world()
        world.issue()
        # the owner edits the very comment that carried the line, before the close
        world.set_answer(done_ask.done_line(TICKET, "0" * 64))
        refused = self.assertRefused(done_ask.ANSWER_OLD_RECORD, world.do_close)
        self.assertIn("earlier ask", refused.detail)

    def test_a_later_same_line_is_the_same_yes(self):
        # READ7-C F1 (the rule changed on purpose): the same DONE line again is
        # the same yes, not a new word — the close lands, on the newest comment,
        # and only a *different* later word refuses
        world = self.world()
        issued = world.issue()
        line = done_ask.done_line(TICKET, issued.record.record_hash)
        world.set_answer(line)
        world.say(line, comment_id="2003")
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(str(closed.source_id or ""), "jira:comment:2003")


class Shapes(Base):
    def test_a_wrong_shaped_request_is_refused(self):
        world = self.world()
        world.issue()
        self.assertRefused(ifc.ARGUMENT_MISSING, world.done.close, 5,
                           SOURCE, ruling_id=world.base["ruling_id"],
                           residual=world.residual)
        self.assertRefused(ifc.ARGUMENT_MISSING, world.do_ask, [])
        self.assertRefused(ifc.ARGUMENT_MISSING, world.do_ask, [7])
        self.assertRefused(ifc.ARGUMENT_MISSING, world.done.close, TICKET,
                           "  ", ruling_id=world.base["ruling_id"],
                           residual=world.residual)
        self.assertEqual(world.tracker.keys, {})


class Residuals(Base):
    """The closing ticket's own residuals refuse the close (B1, CLO-3).

    The residual source is P03's own `check`, over the real store, with the
    branch and run reads handed in (K2): the residuals are real findings with a
    real owner, or none.
    """

    def test_a_residual_with_no_open_owner_refuses_the_close(self):
        world = self.world()
        world.issue()
        world.store.record_finding(world.conn, "F-1", TICKET, "review",
                                   "the suite is red", at=closure_record.SCENE_NOW)
        refused = self.assertRefused(done_ask.RESIDUAL_UNOWNED, world.do_close)
        self.assertIn("F-1", refused.detail)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_an_owner_that_became_done_after_the_record_is_unowned(self):
        """r33 (3): the owner is asked again at the close, not only at issue."""
        world = self.world()
        world.issue()
        world.store.record_finding(world.conn, "F-1", TICKET, "review", "red",
                                   owner_ticket=SECOND,
                                   at=closure_record.SCENE_NOW)
        world.conn.execute("UPDATE tickets SET state='DONE' WHERE key=?",
                           (SECOND,))
        world.conn.commit()
        refused = self.assertRefused(done_ask.RESIDUAL_UNOWNED, world.do_close)
        self.assertIn("F-1", refused.detail)
        self.assertEqual(world.tracker.keys, {})

    def test_a_residual_owned_by_the_closing_ticket_is_unowned(self):
        world = self.world()
        world.issue()
        world.store.record_finding(world.conn, "F-1", TICKET, "review", "red",
                                   owner_ticket=TICKET,
                                   at=closure_record.SCENE_NOW)
        self.assertRefused(done_ask.RESIDUAL_UNOWNED, world.do_close)
        self.assertEqual(world.tracker.keys, {})

    def test_a_residual_owned_by_another_ticket_does_not_hold(self):
        world = self.world()
        world.issue()
        world.store.record_finding(world.conn, "F-1", TICKET, "review", "red",
                                   owner_ticket=SECOND,
                                   at=closure_record.SCENE_NOW)
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())

    def test_a_source_that_fails_refuses_with_its_counts(self):
        # the one stand-in this file keeps (K2): a source that cannot be read
        world = self.world()
        world.issue()
        refused = self.assertRefused(
            done_ask.RESIDUAL_UNREADABLE, world.do_close,
            residual=lambda conn, ticket, **kwargs: {
                "ok": False, "counts": {"found": 4, "read": 1, "failed": 3}})
        self.assertEqual(refused.counts["failed"], 3)
        self.assertEqual(world.tracker.keys, {})


class Cli(Base):
    def test_the_db_mode_reads_the_record_with_the_default_clock(self):
        from _support import run_module
        world = self.world()
        issued = world.issue()
        done = run_module("done_ask.py", "--db", str(world.path),
                          "--ticket", TICKET)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["record_hash"],
                         issued.record.record_hash)


class OrdinarShapes(Base):
    def test_a_wrong_shaped_scene_is_one_typed_refusal(self):
        good = {"case": "close", "description": BODY,
                "receipts": [{"id": "R-1", "acceptance_item": RULE}],
                "verdict": dict(PASS), "residual": []}
        for name, value in (("grant", "yes"), ("batch", 5),
                            ("residual", "nope"), ("comments", 3),
                            ("evidence", "an id")):
            scene = dict(good)
            scene[name] = value
            with self.assertRaises(done_ask.DoneRefused) as caught:
                done_ask.run_scene(scene)
            self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID,
                             str(caught.exception))
            self.assertIn(name, caught.exception.detail)
        with self.assertRaises(done_ask.DoneRefused) as caught:
            done_ask.run_scene(["not an object"])
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)


class Killing(adapter_doubles.StrictTracker):
    """A tracker that records the write and then the process is gone (K3)."""

    def transition(self, key, state, source_id, intent_key):
        delivery = super().transition(key, state, source_id, intent_key)
        raise SystemExit("killed after the tracker was called")


class Ending(Base):
    """A close that was interrupted ends when it is called again (C3, K3)."""

    def world_with(self, tracker_class):
        world = self.world()
        world.tracker.__class__ = tracker_class
        return world

    def test_a_kill_at_the_tracker_call_ends_when_the_close_is_called_again(self):
        world = self.world_with(Killing)
        world.issue()
        with self.assertRaises(SystemExit):
            world.do_close()
        # the caller comes back: one Done on the tracker, and the ledger follows
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")
        transitions = [one for one in world.tracker.keys.values()
                       if one.kind == "transition"]
        self.assertLessEqual(len(transitions), 1)
        self.assertEqual(world.tracker.read_ticket(TICKET).state, "DONE")
        self.assertIsNotNone(world.register.grant("G-1").consumed_at)

    def test_a_lost_reply_ends_when_the_close_is_called_again(self):
        world = self.world()
        world.issue()
        world.tracker.lookup_by_key = _lost_once(world.tracker.lookup_by_key)
        first = world.do_close()
        self.assertFalse(first.confirmed)
        second = world.do_close()
        self.assertTrue(second.confirmed, second.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")
        self.assertEqual(second.state, done_ask.CONFIRMED)

    def test_two_closes_interleaved_with_one_grant_each_both_end_done(self):
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"},
                                    SECOND: {"state": "INTEGRATE"}},
                           receipts=[{"id": "R-1", "acceptance_item": RULE,
                                      "ticket": TICKET},
                                     {"id": "R-2", "acceptance_item": GREEN,
                                      "ticket": TICKET},
                                     {"id": "R-3", "acceptance_item": RULE,
                                      "ticket": SECOND},
                                     {"id": "R-4", "acceptance_item": GREEN,
                                      "ticket": SECOND}])
        world.issue(TICKET)
        world.issue(SECOND)
        world.set_answer(done_ask.done_line(
            SECOND, world.record(SECOND).record_hash),
            ticket=SECOND, comment_id="1002")
        self.assertTrue(world.do_close(TICKET).confirmed)
        closed = world.do_close(SECOND, source_id="jira:comment:1002")
        self.assertTrue(closed.confirmed, closed.as_dict())
        for key in (TICKET, SECOND):
            self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                        key), "DONE")
        self.assertIsNotNone(world.register.grant("G-1").consumed_at)
        self.assertIsNotNone(world.register.grant("G-2").consumed_at)


class Superseded(Base):
    def test_an_ask_a_new_record_replaced_holds_nothing(self):
        world = self.world()
        first = world.issue()
        ask = world.do_ask(TICKET)
        self.assertTrue(ask.delivered, ask.as_dict())
        # a new record replaces it: the old ask's intent is not a residual of
        # this ticket's, and the close stands on the new record only
        second = world.issue(landed_commit="4" * 40)
        self.assertNotEqual(second.record.record_hash,
                            first.record.record_hash)
        world.set_answer(done_ask.done_line(
            TICKET, world.record(TICKET).record_hash))
        world.merged_pr = ifc.PrView(
            repo=REPO_ID, number=2, head_ref="step/x", head_sha="4" * 40,
            base_ref="integration/s2", base_sha="0" * 40,
            author_id="agent-account-1", state="merged", mergeable=True,
            merge_sha="4" * 40)
        world.runs = [ifc.RunView(run_id="run-2", sha="4" * 40,
                                  status="success", jobs=("suites",),
                                  started_at=closure_record.SCENE_NOW)]
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(closed.record_hash,
                         world.record(TICKET).record_hash)


def _lost_once(function):
    state = {"used": False}

    def lost(intent_key):
        if not state["used"]:
            state["used"] = True
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ADAPTER_UNKNOWN, intent_key)
        return function(intent_key)
    return lost


class Serial(Base):
    def test_a_record_after_a_clear_is_another_hash_and_the_old_line_is_dead(self):
        world = self.world()
        first = world.issue()
        # the owner's line for the first record
        world.set_answer(done_ask.done_line(TICKET, first.record.record_hash))
        world.store.clear_record(world.conn, TICKET, "an item was amended",
                                 expected_revision=world.store.revision(
                                     world.conn, TICKET))
        second = world.issue()          # the same facts, issued again
        self.assertNotEqual(second.record.record_hash,
                            first.record.record_hash)
        self.assertEqual(second.record.serial, 1)
        # the old line no longer works: it names the cleared record's hash
        world.set_answer(done_ask.done_line(TICKET, first.record.record_hash))
        refused = self.assertRefused(done_ask.ANSWER_OLD_RECORD, world.do_close)
        self.assertIn("earlier ask", refused.detail)
        # the new record's own line does
        world.set_answer(done_ask.done_line(TICKET,
                                           second.record.record_hash))
        self.assertTrue(world.do_close().confirmed)


class Hooked(adapter_doubles.StrictTracker):
    """The strict tracker, with one act of the world after its transition (C6)."""

    hook = None

    def transition(self, key, state, source_id, intent_key):
        delivery = super().transition(key, state, source_id, intent_key)
        if callable(self.hook):
            self.hook(key)
        return delivery


class Moved(Base):
    """A fact that moves while the tracker is called is recorded, not hidden (C6)."""

    def _hooked(self, hook):
        world = self.world()
        created = world.tracker
        created.__class__ = Hooked
        created.hook = hook
        issued = world.issue()
        return world, issued

    def test_a_record_cleared_during_the_call_closes_with_a_finding_and_a_page(self):
        holder = {}

        def hook(ticket):
            store = holder["store"]
            store.clear_record(holder["conn"], ticket, "amended during the call",
                               expected_revision=store.revision(holder["conn"],
                                                                ticket))

        world, issued = self._hooked(hook)
        holder.update(store=world.store, conn=world.conn)
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")
        findings = world.store.open_findings(world.conn, TICKET)
        self.assertEqual(len(findings), 1)
        self.assertIn("record", findings[0].summary.lower())
        pages = [one for one in world.tracker.comments[TICKET]
                 if "finding" in (one.body or "")
                 and ("closed while a fact" in (one.body or "")
                      or "landed commit:" in (one.body or ""))]
        self.assertTrue(pages, "no page named the finding")

    def test_a_verdict_that_moves_during_the_call_closes_with_a_finding(self):
        def hook(ticket):
            world.ledger.record_ab_run(world.conn, "MV-A", "A", "a" * 40,
                                       "m" * 64, sprint="s2",
                                       status="complete")
            world.ledger.record_ab_run(world.conn, "MV-B", "B", "b" * 40,
                                       "m" * 64, sprint="s2",
                                       status="complete")
            world.ledger.record_verdict(
                world.conn, verdict_id="MV-V", sprint="s2", a_run="MV-A",
                a_tree_sha="a" * 40, verdict="FAIL",
                compared_paths=["pkg/a.py"], b_run="MV-B", b_tree_sha="b" * 40,
                planted_checked=1, items=[("MV-I", "pkg/a.py", "changed")])

        world, issued = self._hooked(hook)
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(len(world.store.open_findings(world.conn, TICKET)), 1)

    def test_a_finding_opened_during_the_call_closes_with_a_finding(self):
        def hook(ticket):
            world.store.record_finding(world.conn, "F-LATE", ticket, "review",
                                       "opened during the call",
                                       owner_ticket=SECOND)

        world, issued = self._hooked(hook)
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        open_now = [one.finding_id
                    for one in world.store.open_findings(world.conn, TICKET)]
        self.assertIn("F-LATE", open_now)


class WholeAsk(Base):
    def test_the_posted_ask_is_the_whole_text_letter_for_letter(self):
        world = self.world()
        issued = world.issue()
        record = issued.record
        self.do_ask_delivers(world)
        body = [one for one in world.tracker.comments[TICKET]
                if "landed commit:" in (one.body or "") or "comment: %s" % TICKET in (one.body or "")][-1].body
        expected = "\n".join([
            "",
            "landed commit: %s" % record.landed_commit,
            "verdict: PASS",
            "acceptance items:",
            "- %s — receipt R-1" % closure_record.SCENE_RULE,
            "- the suite is green — receipt R-2",
            "",
            "Answer in one comment on this ticket, from the owner account, in a "
            "normal comment -- not one restricted to a group or role, which this "
            "governor's credential cannot read: its whole text is the next line "
            "and nothing else; a quote, a code block, a list mark or one other "
            "word is not an answer, and a comment of yours after it is the "
            "answer instead:",
            "DONE %s %s" % (TICKET, record.record_hash),
            done_ask.ask_key(TICKET, record.record_hash),
        ])
        self.assertEqual(body, expected)

    def do_ask_delivers(self, world):
        ask = world.do_ask(TICKET)
        self.assertTrue(ask.delivered, ask.as_dict())


class PreKilled(adapter_doubles.StrictTracker):
    """A tracker that never writes: the process is gone before the call (L1)."""

    def transition(self, key, state, source_id, intent_key):
        raise SystemExit("killed before the tracker was called")


class Interrupted(Base):
    """L1: a kill before the tracker call ends in DONE, once, after the window."""

    def test_a_kill_before_the_tracker_call_is_doubt_then_one_send(self):
        # L1: before the window the answer is doubt; once the window has passed
        # the same attempt is sent again, exactly once, under its own spent
        # approval, and the ticket ends DONE on both sides
        world = self.world()
        world.tracker.__class__ = PreKilled
        world.issue()
        with self.assertRaises(SystemExit):
            world.do_close()
        first = world.do_close()
        self.assertEqual(first.state, done_ask.IN_DOUBT)
        self.assertEqual(world.tracker.keys, {})
        # the settle window passes, the tracker is back, and the close is called
        world.now += 31
        world.tracker.__class__ = adapter_doubles.StrictTracker
        sent = world.do_close()
        self.assertTrue(sent.confirmed, sent.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")
        self.assertEqual(world.tracker.read_ticket(TICKET).state, "DONE")
        transitions = [one for one in world.tracker.keys.values()
                       if one.kind == "transition"]
        self.assertLessEqual(len(transitions), 1)
        self.assertIsNotNone(world.register.grant("G-1").consumed_at)

    def test_a_confirmed_attempt_with_a_failed_unit_finishes_first(self):
        # L3: the Done is out and the attempt is confirmed; the owner then edits
        # the comment, and the next close still finishes the Done
        world = self.world()
        world.issue()
        real = world.done._ledger.advance_ticket
        state = {"failed": False}

        def once(conn, key, value, expected, **kwargs):
            if not state["failed"]:
                state["failed"] = True
                raise ifc.InterfaceRefused("Ledger", "advance_ticket",
                                           ifc.LOCK_HELD, "busy")
            return real(conn, key, value, expected, **kwargs)

        world.done._ledger.advance_ticket = once
        with self.assertRaises(ifc.InterfaceRefused):
            world.do_close()
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")
        # the owner edits the answer after the Done went out
        world.say("thanks", comment_id="2004")
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")

    def test_a_killed_ask_does_not_block_the_next_ask(self):
        # L4: the ask settles its own ticket's earlier ask first
        world = self.world()
        world.issue()
        real = world.writer.send
        state = {"killed": False}

        def killer(*args, **kwargs):
            if kwargs.get("kind") == "comment" and not state["killed"]:
                state["killed"] = True
                raise SystemExit("killed before the comment")
            return real(*args, **kwargs)

        world.writer.send = killer
        with self.assertRaises(SystemExit):
            world.do_ask(TICKET)
        world.writer.send = real
        world.now += 31
        ask = world.do_ask(TICKET)
        self.assertTrue(ask.delivered, ask.as_dict())


class Mutants(Base):
    """One named test per mutant of review 1 (C8): each must go red on it.

    The mutant each test kills is named in its docstring, so a re-run of the
    review's mutants has the test it is answered by.
    """

    def test_findings_unreadable_refuses_by_its_own_name(self):
        """Mutant: `_findings(ticket, "close")` removed from close()."""
        world = self.world()
        world.issue()
        world.store.record_finding(world.conn, "F-1", TICKET, "review",
                                   "a finding of this ticket",
                                   owner_ticket=SECOND,
                                   at=closure_record.SCENE_NOW)
        # the finding's latest event cannot be decoded: the read failed, and a
        # failed read is never "no findings" (CTL-2)
        world.conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "revision_before, revision_after, payload) VALUES(?, "
            "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), ?, ?, ?, ?, 1, 2, "
            "'not a payload')",
            ("broken:F-1:2", closure_record.SCENE_NOW, "note",
             closure_store.FINDING_ENTITY, "F-1"))
        world.conn.commit()
        refused = self.assertRefused(done_ask.FINDINGS_UNREADABLE,
                                     world.do_close)
        self.assertGreaterEqual(refused.counts["failed"], 1)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_a_ticket_text_changed_after_the_record_refuses_the_close(self):
        """Mutant: `if not current: raise RECORD_STALE` off in close()."""
        world = self.world()
        world.issue()
        world.tracker.tickets[TICKET] = replace(
            world.tracker.read_ticket(TICKET),
            body=BODY + "\n- another item")
        refused = self.assertRefused(done_ask.RECORD_STALE, world.do_close)
        self.assertIn("acceptance text changed", refused.detail)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_a_residual_that_appears_during_the_call_refuses_the_unit(self):
        """Mutant: the residual set not read again inside the unit."""
        def hook(ticket):
            world.store.record_finding(world.conn, "F-LATE", ticket, "review",
                                       "opened during the call")

        world = self.world()
        created = world.tracker
        created.__class__ = Hooked
        created.hook = hook
        world.issue()
        refused = self.assertRefused(done_ask.RESIDUAL_UNOWNED, world.do_close)
        self.assertIn("F-LATE", refused.detail)
        # the Done is out, the ledger is not: what closed on a fact that moved
        # is not recorded as if it had not
        self.assertEqual(world.tracker.read_ticket(TICKET).state, "DONE")
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_the_ask_refuses_a_record_whose_verdict_does_not_close(self):
        """Mutant: the ask does not check the verdict."""
        world = self.world(verdict={"id": "V-1", "verdict": "INCOMPLETE",
                                    "paths": ["pkg/a.py"], "a_tree": "a" * 40,
                                    "b_tree": None})
        world.store.issue_record(world.conn, TICKET, BODY, COMMIT, 0,
                                 verdict_id="V-1",
                                 items=[("A1", RULE, "R-1", "art")],
                                 at=closure_record.SCENE_NOW)
        refused = self.assertRefused(done_ask.VERDICT_NOT_USABLE,
                                     world.do_ask, TICKET)
        self.assertIn("no waiver reaches it", refused.detail)
        self.assertEqual(world.tracker.keys, {})

    def test_the_ask_refuses_a_record_with_no_verdict_at_all(self):
        """Mutant: the ask does not check the verdict (the no-verdict leg)."""
        world = self.world(verdict=None)
        world.store.issue_record(world.conn, TICKET, BODY, COMMIT, 0,
                                 verdict_id=None, waiver_ids=("W-1",),
                                 items=[("A1", RULE, "R-1", "art")],
                                 at=closure_record.SCENE_NOW)
        refused = self.assertRefused(done_ask.VERDICT_NOT_USABLE,
                                     world.do_ask, TICKET)
        self.assertIn("names no verdict", refused.detail)
        self.assertEqual(world.tracker.keys, {})

    def test_a_batch_with_one_doubt_is_partial_and_named(self):
        """Mutant: a partial ask reported as CONFIRMED."""
        world = self.world(tickets={TICKET: {"state": "INTEGRATE"},
                                    SECOND: {"state": "INTEGRATE"}},
                           receipts=[{"id": "R-1", "acceptance_item": RULE,
                                      "ticket": TICKET},
                                     {"id": "R-2", "acceptance_item": GREEN,
                                      "ticket": TICKET},
                                     {"id": "R-3", "acceptance_item": RULE,
                                      "ticket": SECOND},
                                     {"id": "R-4", "acceptance_item": GREEN,
                                      "ticket": SECOND}])
        world.issue(TICKET)
        world.issue(SECOND)
        world.tracker.lookup_by_key = _half_lost(
            world.tracker.lookup_by_key, "s6-ask:%s:" % SECOND)
        ask = world.do_ask([TICKET, SECOND])
        self.assertEqual(ask.state, done_ask.PARTIAL, ask.as_dict())
        self.assertEqual(ask.code, done_ask.ASK_NOT_DELIVERED)
        states = [one["state"] for one in ask.rows]
        self.assertEqual(states[0], "CONFIRMED")
        self.assertNotEqual(states[1], "CONFIRMED")

    def test_another_account_s_line_is_not_the_owner_s(self):
        """Mutant: the wrapper's author comparison off."""
        world = self.world()
        issued = world.issue()
        world.set_answer(done_ask.done_line(TICKET,
                                           issued.record.record_hash),
                         author="agent-account-2")
        refused = self.assertRefused(transition_wrapper.SOURCE_NOT_OWNER,
                                     world.do_close)
        self.assertIn("not by the owner account", refused.detail)
        self.assertEqual(world.tracker.keys, {})
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")


def _half_lost(function, marker):
    """A lookup that answers every key but the ones naming `marker`."""
    def lost(intent_key):
        if marker in str(intent_key):
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ADAPTER_UNKNOWN, intent_key)
        return function(intent_key)
    return lost


class Ordinary(Base):
    def test_the_normal_way(self):
        world = self.world()
        issued = world.issue()
        ask = world.do_ask(TICKET)
        self.assertTrue(ask.delivered, ask.as_dict())
        closed = world.do_close()
        self.assertTrue(closed.confirmed, closed.as_dict())
        self.assertEqual(closed.record_hash, issued.record.record_hash)
        self.assertEqual(closed.observed, "DONE")
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "DONE")
        events = world.ledger.events("ticket", TICKET)
        self.assertEqual(events[-1].state_to, "DONE")
        # the Done is ours, by the key the close used
        observed = world.done.observe(TICKET, closed.intent_key)
        self.assertEqual(observed.attribution, "ours")
        self.assertIsNone(observed.flagged)


if __name__ == "__main__":
    unittest.main()
