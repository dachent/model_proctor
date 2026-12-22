#!/usr/bin/env python3
"""P01: the state service through `take()`, the real entrance (R1-R10).

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import grant_register  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import resume  # noqa: E402
import state_commands  # noqa: E402
import state_service  # noqa: E402


class Tracker:
    def __init__(self, state="DONE"):
        self.state = state

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state=self.state, revision=0)


INCIDENT = {"id": "INC-1", "lane": "s1/a", "target": "w", "rules": ["r"],
            "status": "open", "opened_at": "2026-12-22T10:00:00",
            "opened_by": "lead", "channel": "seed"}


class _Base(unittest.TestCase):
    INCIDENTS = ()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p01-cmd-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.db.parent.mkdir(parents=True)
        self.ledger = ledger_module.Ledger.create(self.db)
        self.addCleanup(self.ledger.close)
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.spool = self.tmp / "spool"
        self.spool.mkdir()
        self.state_root = self.tmp / "sr"
        self.state_root.mkdir()
        self.conn = self.ledger.connection()
        (self.db.parent / "incidents.json").write_text(json.dumps(
            {"schema": "bvh.incidents/v1",
             "incidents": list(self.INCIDENTS)}), encoding="utf-8")
        incidents_migrate.import_json(self.conn)
        self.import_session("S-1", "s1/a")
        self.import_session("S-2", "s1/b")
        self.commands = self.commands_on()

    def commands_on(self, **options):
        made = state_commands.StateCommands(
            self.db, self.spool, self.state_root, ledger=self.ledger,
            register=self.register, **options)
        self.addCleanup(made.close)
        return made

    def import_session(self, sid, lane):
        if self.conn.execute("SELECT 1 FROM sessions WHERE sid=?",
                             (sid,)).fetchone():
            return
        self.conn.execute(
            "INSERT INTO sessions(sid, name, lane, sprint, host_session_id, "
            "state) VALUES(?, ?, ?, 's1', ?, 'imported')",
            (sid, ">> s1/" + lane.split("/")[-1], lane, "hs-" + sid))

    def ticket(self, key, state="CODING"):
        self.ledger.create_ticket(self.conn, key, "a ticket",
                                  at="2026-12-22T10:00:00")
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING", "VERIFY",
                     "REVIEW", "INTEGRATE", "DONE"):
            self.ledger.advance_ticket(
                self.conn, key, step,
                self.ledger.current_revision(self.conn, "ticket", key),
                at="2026-12-22T10:00:00")
            if step == state:
                break
        return key

    def put(self, *, rid=None, sid="S-1", verb="next", payload=None,
            ticket=None, revision=None, resume_hash=None):
        request = ifc.StateRequest(
            request_id=rid or "R-" + uuid.uuid4().hex[:8], sid=sid, verb=verb,
            register_revision=(self.register.revision(ticket)
                               if revision is None else revision),
            ticket_key=ticket, payload=payload if payload is not None else {},
            requested_at="2026-12-22T10:00:00", resume_hash=resume_hash)
        state_service.write_request(self.spool, request)
        return request

    def raw(self, sid, rid, body):
        folder = self.spool / sid
        folder.mkdir(exist_ok=True)
        (folder / ("req-%s.json" % rid)).write_text(
            body if isinstance(body, str) else json.dumps(body),
            encoding="utf-8")

    def answered(self, sid, rid):
        answer = state_service.read_answer(self.spool, sid, rid)
        return "ok" if answer.ok else answer.code

    def rows(self):
        return self.conn.execute("SELECT COUNT(*) FROM spool_requests"
                                 ).fetchone()[0]


class Queue(_Base):
    """R1: one bad request never stops another."""

    def test_a_bad_file_among_good_ones_does_not_stop_the_tick(self):
        bad = {
            "unknown_verb": '{"request_id": "R-bad", "sid": "S-1", '
                            '"verb": "status", "register_revision": 0, '
                            '"payload": {}, "requested_at": "x"}',
            "not_json": "this is not json",
            "payload_list": '{"request_id": "R-bad", "sid": "S-1", '
                            '"verb": "next", "register_revision": 0, '
                            '"payload": [1], "requested_at": "x"}',
            "huge_revision": '{"request_id": "R-bad", "sid": "S-1", '
                             '"verb": "next", "register_revision": '
                             '100000000000000000000, "payload": {}, '
                             '"requested_at": "x"}',
        }
        for name, body in bad.items():
            with self.subTest(case=name):
                for entry in list(self.spool.iterdir()):
                    shutil.rmtree(entry, ignore_errors=True)
                self.conn.execute("DELETE FROM spool_requests")
                self.raw("S-1", "R-bad-" + name,
                         body.replace("R-bad", "R-bad-" + name))
                good = self.put(rid="R-good-" + name, payload={})
                answers, named = self.commands.take()
                self.assertEqual(self.answered("S-1", "R-good-" + name), "ok")
                self.assertIn(self.answered("S-1", "R-bad-" + name),
                              ("request_invalid", "stale_revision",
                               "spool_unreadable"))
                self.assertEqual(named, [])
                self.assertGreaterEqual(len(answers), 1)
                self.assertEqual(good.sid, "S-1")

    def test_a_tick_publishes_one_snapshot_and_the_tick_goes_on(self):
        self.put(rid="R-1")
        self.put(rid="R-2")
        self.commands.take()
        first = state_service.read_snapshot(self.state_root)
        self.assertFalse(first.stale, first.reason)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
        self.commands_on().take()
        second = state_service.read_snapshot(self.state_root)
        self.assertEqual(second.tick, first.tick + 1)


class AnswerArrives(_Base):
    """R2: a stored request without an answer file gets it on the next tick."""

    def test_one_id_in_two_sessions_is_answered_in_both(self):
        self.put(rid="R-1", sid="S-1")
        self.put(rid="R-1", sid="S-2")
        answers, named = self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")
        self.assertEqual(self.answered("S-2", "R-1"), "ok")
        self.assertEqual(named, [])
        self.assertEqual(self.rows(), 2)

    def test_a_lost_answer_file_is_written_on_the_next_tick(self):
        # the request file is gone too (the spool was swept): the answer comes
        # from the stored row, not from the file
        self.put(rid="R-1")
        self.commands.take()
        answer_path = state_service.answer_path(self.spool, "S-1", "R-1")
        request_path = state_service.request_path(self.spool, "S-1", "R-1")
        answer_path.unlink()
        request_path.unlink()
        self.commands_on().take()
        self.assertTrue(answer_path.is_file())
        self.assertEqual(self.answered("S-1", "R-1"), "ok")

    def test_the_same_id_with_other_content_is_refused(self):
        self.put(rid="R-1")
        self.commands.take()
        self.raw("S-1", "R-1", {"request_id": "R-1", "sid": "S-1",
                                "verb": "reconcile", "register_revision": 0,
                                "payload": {}, "requested_at": "x"})
        self.put(rid="R-2")
        answers, named = self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")
        self.assertEqual(self.answered("S-1", "R-2"), "ok")

    def test_every_answered_request_has_its_ledger_event(self):
        self.put(rid="R-1")
        self.commands.take()
        events = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='spool_request'"
        ).fetchone()[0]
        self.assertEqual(events, 1)


class Revisions(_Base):
    def test_an_old_register_revision_is_refused(self):
        carried = self.register.revision(None)
        self.register.place_hold(
            "merge", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        self.put(rid="R-old", revision=carried)
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-old"), "stale_revision")

    def test_a_newer_revision_is_request_invalid(self):
        self.put(rid="R-new", revision=self.register.revision(None) + 1)
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-new"), "request_invalid")

    def test_a_change_on_ticket_a_leaves_b_valid(self):
        self.ticket("P-A")
        self.ticket("P-B")
        carried = self.register.revision("P-B")
        self.ledger.advance_ticket(
            self.conn, "P-A", "VERIFY",
            self.ledger.current_revision(self.conn, "ticket", "P-A"),
            at="2026-12-22T10:00:00")
        self.put(rid="R-b", revision=carried, ticket="P-B",
                 payload={"tickets": ["P-B"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-b")
        self.assertTrue(answer.ok, answer.code)
        self.assertEqual(answer.payload["action"]["ticket"], "P-B")

    def test_a_request_after_a_resume_carries_its_hash(self):
        pack = resume.build(self.conn, register=self.register,
                            session_sid="S-1")
        self.put(rid="R-none")
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-none"), "stale_revision")
        self.put(rid="R-wrong", resume_hash="0" * 64)
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-wrong"), "stale_revision")
        self.put(rid="R-right", resume_hash=pack.sha256)
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-right"), "ok")

    def test_the_snapshot_names_the_current_revision(self):
        self.register.place_hold(
            "merge", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        self.commands.publish()
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertEqual(snapshot.payload["register_revision"],
                         self.register.revision(None))


class Writer(_Base):
    def test_an_agent_verb_is_refused(self):
        agent = self.commands_on(role="agent")
        self.put(rid="R-1")
        with self.assertRaises(state_commands.CommandsRefused) as caught:
            agent.take()
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        request = ifc.StateRequest(request_id="R-2", sid="S-1", verb="next",
                                   register_revision=0, payload={})
        with self.assertRaises(state_commands.CommandsRefused):
            agent.apply(request)
        self.assertEqual(self.rows(), 0)


class NextDecision(_Base):
    """R4: the requester asks which tickets; the ledger decides."""

    def test_a_done_ticket_is_not_handed_out(self):
        self.ticket("P-1", "DONE")
        self.put(rid="R-1", payload={"tickets": ["P-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["named"][0]["why"],
                         "the ticket is DONE")

    def test_an_unknown_ticket_is_not_handed_out(self):
        self.put(rid="R-1", payload={"tickets": ["NOPE-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["named"][0]["why"],
                         "no ticket in the ledger")

    def test_the_requester_cannot_mark_work_gated_or_lead_owned(self):
        self.ticket("P-1")
        self.put(rid="R-1", payload={"tickets": ["P-1"],
                                     "items": [{"id": "x", "owner": "lead"}]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertEqual(answer.payload["action"]["ticket"], "P-1")
        self.assertFalse(answer.payload["action"]["gated"])

    def test_a_hold_on_the_lane_gates_its_ticket(self):
        self.ticket("P-1")
        self.register.place_hold(
            "s1/a", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        self.put(rid="R-1", payload={"tickets": ["P-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIsNone(answer.payload["action"])
        self.assertIn("gated_by_hold:", answer.payload["named"][0]["why"])

    def test_a_hold_on_another_scope_gates_nothing(self):
        self.ticket("P-1")
        self.register.place_hold(
            "merge", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        self.put(rid="R-1", payload={"tickets": ["P-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertEqual(answer.payload["action"]["ticket"], "P-1")

    def test_lead_owned_work_goes_on_during_a_hold(self):
        self.ticket("P-1")
        self.ticket("P-2")
        self.import_session("S-2", "s1/b")
        self.register.place_hold(
            "s1/a", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        self.put(rid="R-1", sid="S-1", payload={"tickets": ["P-1"]})
        self.put(rid="R-2", sid="S-2", payload={"tickets": ["P-2"]})
        self.commands.take()
        gated = state_service.read_answer(self.spool, "S-1", "R-1")
        other = state_service.read_answer(self.spool, "S-2", "R-2")
        self.assertIsNone(gated.payload["action"])
        self.assertEqual(other.payload["action"]["ticket"], "P-2")
        self.assertFalse(other.payload["action"]["gated"])

    def test_a_ticket_leased_by_another_session_is_not_handed_out(self):
        import lease_store
        self.ticket("P-1")
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        leases.acquire(schema_kind(), "P-1", "S-2",
                       (ifc.ProcessIdentity.current(),), 600)
        self.put(rid="R-1", sid="S-1", payload={"tickets": ["P-1"]})
        self.commands_on(leases=leases).take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIsNone(answer.payload["action"])
        self.assertIn("leased_by:", answer.payload["named"][0]["why"])

    def test_a_session_with_no_lane_is_refused(self):
        self.conn.execute("INSERT INTO sessions(sid, name, state) VALUES("
                          "'S-3', '>> s1/nowhere', 'imported')")
        self.put(rid="R-1", sid="S-3", payload={"tickets": []})
        self.commands.take()
        self.assertEqual(self.answered("S-3", "R-1"), "policy_refused")


class Incidents(_Base):
    """R5: the incident store on this connection; the JSON file is no fallback."""

    INCIDENTS = (INCIDENT,)

    def test_a_blocked_lane_is_named_and_another_goes_on(self):
        self.ticket("P-1")
        self.ticket("P-2")
        self.put(rid="R-a", sid="S-1", payload={"tickets": ["P-1"]})
        self.put(rid="R-b", sid="S-2", payload={"tickets": ["P-2"]})
        self.commands.take()
        blocked = state_service.read_answer(self.spool, "S-1", "R-a")
        other = state_service.read_answer(self.spool, "S-2", "R-b")
        self.assertIn("lane_blocked:INC-1", blocked.payload["named"][0]["why"])
        self.assertEqual(other.payload["action"]["ticket"], "P-2")

    def test_the_json_file_is_no_fallback(self):
        self.ticket("P-1")
        (self.db.parent / "incidents.json").unlink()
        self.put(rid="R-1", sid="S-1", payload={"tickets": ["P-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIn("lane_blocked:", answer.payload["named"][0]["why"])

    def test_unreadable_holds_hand_out_nothing_and_say_why(self):
        self.ticket("P-1")
        self.register.place_hold(
            "merge", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        self.conn.execute("UPDATE owner_holds SET reason='edited'")
        self.put(rid="R-1", sid="S-1", payload={"tickets": ["P-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["reason"], "holds_unreadable")
        self.assertEqual(answer.payload["parts"]["holds"]["state"],
                         "unreadable")

    def test_a_custody_placement_for_a_blocked_lane_is_refused(self):
        self.ticket("P-1")
        import incidents_store
        with self.assertRaises(Exception):
            incidents_store.require_custody(self.conn, lane="s1/a",
                                            target="w")
        self.put(rid="R-1", sid="S-1", payload={"tickets": ["P-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIn("lane_blocked:", answer.payload["named"][0]["why"])


class TaintedTarget(_Base):
    """R5: the target of a placement is checked by require_custody."""

    INCIDENTS = (dict(INCIDENT, lane="s1/other", target="P-1"),)

    def test_a_tainted_target_is_refused_by_require_custody(self):
        self.ticket("P-1")
        self.put(rid="R-1", sid="S-1", payload={"tickets": ["P-1"]})
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertIsNone(answer.payload["action"])
        self.assertIn("custody_refused:", answer.payload["named"][0]["why"])


def schema_kind():
    import state_schema
    return "ticket" if "ticket" in state_schema.LEASE_KINDS \
        else state_schema.LEASE_KINDS[0]


class Reconcile(_Base):
    """R6: no transaction is open while the network work runs."""

    class Counting:
        def __init__(self, seen, fail=False, probe=None):
            self.calls = 0
            self.seen = seen
            self.fail = fail
            self.probe = probe

        def reconcile(self, adapter):
            self.calls += 1
            if self.probe is not None:
                self.probe()
            if self.fail:
                raise OSError("the remote is down")
            return []

    def test_the_writer_is_called_and_no_lock_is_held(self):
        dbfile = str(self.db)
        seen = []

        def probe():
            other = sqlite3.connect(dbfile, timeout=0.2, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                seen.append("free")
            except sqlite3.Error as exc:
                seen.append("LOCKED: %s" % exc)
            finally:
                other.close()

        writer = self.Counting(seen, probe=probe)
        self.put(rid="R-1", verb="reconcile")
        self.commands_on(writer=writer, adapter=object()).take()
        self.assertEqual(writer.calls, 1)
        self.assertEqual(seen, ["free"])
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertTrue(answer.ok, answer.code)

    def test_a_failed_reconcile_is_not_a_plain_ok(self):
        writer = self.Counting([], fail=True)
        self.put(rid="R-1", verb="reconcile")
        self.commands_on(writer=writer, adapter=object()).take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertFalse(answer.payload["settled"])
        self.assertFalse(answer.payload["complete"])

    def test_an_unreadable_lease_store_is_named(self):
        import lease_store
        leases = lease_store.LeaseStore(self.db)
        leases.close()
        self.put(rid="R-1", verb="reconcile")
        self.commands_on(leases=leases).take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertEqual(answer.payload["leases"]["state"], "unreadable")


class Ordinary(_Base):
    def test_the_walk_init_next_restart_resume_reconcile(self):
        self.ticket("P-1")
        self.put(rid="R-init", verb="init")
        self.commands.take()
        init = state_service.read_answer(self.spool, "S-1", "R-init")
        self.assertTrue(init.ok, init.code)
        self.assertIn("checked", init.payload)

        self.put(rid="R-next", payload={"tickets": ["P-1"]})
        self.commands.take()
        nxt = state_service.read_answer(self.spool, "S-1", "R-next")
        self.assertEqual(nxt.payload["action"]["ticket"], "P-1")

        pack = resume.build(self.conn, register=self.register)
        self.assertIn("REGISTER | revision=", pack.text)
        restarted = self.commands_on()
        self.put(rid="R-rec", verb="reconcile")
        restarted.take()
        last = state_service.read_answer(self.spool, "S-1", "R-rec")
        self.assertTrue(last.ok, last.code)
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertFalse(snapshot.stale, snapshot.reason)
        self.assertEqual(snapshot.payload["tickets"]["P-1"], "CODING")


if __name__ == "__main__":
    unittest.main()
