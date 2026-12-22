#!/usr/bin/env python3
"""P01: the state service's verbs on the real stores (LED-1, LED-2, AUT-1).

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import resume  # noqa: E402
import state_commands  # noqa: E402
import state_service  # noqa: E402


class Tracker:
    """A tracker that says what it is told; the ledger is not asked."""

    def __init__(self, state="DONE"):
        self.state = state

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state=self.state, revision=0)


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p01-commands-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.db.parent.mkdir(parents=True)
        self.ledger = ledger_module.Ledger.create(self.db)
        self.addCleanup(self.ledger.close)
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.spool = self.tmp / "spool"
        self.spool.mkdir()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.commands = self.commands_on()

    def commands_on(self, **options):
        made = state_commands.StateCommands(
            self.db, self.spool, self.state_root, ledger=self.ledger,
            register=self.register, **options)
        self.addCleanup(made.close)
        return made

    def request(self, verb, *, revision=None, ticket=None, payload=None,
                rid=None, sid="S-1"):
        return ifc.StateRequest(
            request_id=rid or "R-" + uuid.uuid4().hex[:8], sid=sid, verb=verb,
            register_revision=(self.register.revision(ticket)
                               if revision is None else revision),
            ticket_key=ticket, payload=payload or {},
            requested_at="2026-12-22T10:00:00")

    def event(self, entity_type, entity_id, kind="note", **fields):
        event = ifc.Event(event_id="E-" + uuid.uuid4().hex[:8], kind=kind,
                          entity_type=entity_type, entity_id=entity_id,
                          at="2026-12-22T10:00:00", actor="lead",
                          actor_role="owner", **fields)
        conn = self.ledger.connection()
        return self.ledger.append(
            conn, event,
            self.ledger.current_revision(conn, entity_type, entity_id))

    def to_coding(self, key="PROJ-1"):
        conn = self.ledger.connection()
        self.ledger.create_ticket(conn, key, "the seeded ticket",
                                  at="2026-12-22T10:00:00")
        for state in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING"):
            self.ledger.advance_ticket(
                conn, key, state,
                self.ledger.current_revision(conn, "ticket", key),
                at="2026-12-22T10:00:00")


class StaleRevision(_Base):
    def test_a_request_with_an_old_register_revision_is_refused(self):
        carried = self.register.revision(None)
        self.event("grant", "G-STANDING", kind="note")
        self.assertGreater(self.register.revision(None), carried)
        answer = self.commands.apply(self.request("next", revision=carried,
                                                  payload={"items": []}))
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, ifc.STALE_REVISION)
        self.assertGreater(answer.payload["current"], carried)

    def test_another_tickets_change_leaves_this_request_valid(self):
        self.to_coding("PROJ-A")
        self.to_coding("PROJ-B")
        carried = self.register.revision("PROJ-B")
        self.ledger.advance_ticket(
            self.ledger.connection(), "PROJ-A", "VERIFY",
            self.ledger.current_revision(self.ledger.connection(), "ticket",
                                         "PROJ-A"),
            at="2026-12-22T10:00:00")
        answer = self.commands.apply(self.request(
            "next", revision=carried, ticket="PROJ-B",
            payload={"items": [{"id": "b-work", "gated": True}]}))
        self.assertTrue(answer.ok, answer.code)
        self.assertEqual(answer.payload["action"]["id"], "b-work")


class Writer(_Base):
    def test_an_agent_verb_is_refused(self):
        agent = self.commands_on(role="agent", actor="lane")
        for verb in ("init", "reconcile", "next"):
            with self.subTest(verb=verb):
                with self.assertRaises(
                        state_commands.CommandsRefused) as caught:
                    agent.apply(self.request(verb, payload={"items": []}))
                self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(
            self.ledger.connection().execute(
                "SELECT COUNT(*) FROM spool_requests").fetchone()[0], 0)


class Restart(_Base):
    def test_the_snapshot_shows_the_ledger_not_the_edited_tracker(self):
        self.to_coding("PROJ-1")
        tracker = Tracker("DONE")
        reconcile = self.commands_on(tracker=tracker).apply(self.request(
            "reconcile", payload={"tickets": ["PROJ-1"]}))
        self.assertTrue(reconcile.ok, reconcile.code)
        self.assertEqual(reconcile.payload["deviations"],
                         [{"ticket": "PROJ-1", "ledger": "CODING",
                           "tracker": "DONE"}])

        # restart: a new service object on the same stores, and the board is
        # rendered from the ledger alone
        restarted = self.commands_on(tracker=tracker)
        restarted.publish()
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertFalse(snapshot.stale, snapshot.reason)
        self.assertEqual(snapshot.payload["tickets"]["PROJ-1"], "CODING")

    def test_ordinary_use_walks_init_next_restart_resume_reconcile(self):
        self.to_coding("PROJ-WALK")
        init = self.commands.apply(self.request("init"))
        self.assertTrue(init.ok, init.code)
        self.assertTrue(init.payload["initialized"])

        carried = self.request(
            "next", payload={"items": [{"id": "work-1", "gated": True}]})
        nxt = self.commands.apply(carried)
        self.assertTrue(nxt.ok, nxt.code)
        self.assertEqual(nxt.payload["action"]["id"], "work-1")

        # the same request again: the stored answer, not a second application
        again = self.commands.apply(carried)
        self.assertEqual(again.payload, nxt.payload)
        rows = self.ledger.connection().execute(
            "SELECT COUNT(*) FROM spool_requests").fetchone()[0]
        self.assertEqual(rows, 2)

        restarted = self.commands_on()
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertFalse(snapshot.stale, snapshot.reason)
        pack = resume.build(self.ledger.connection(), register=self.register)
        self.assertTrue(pack.text)
        self.assertEqual(pack.unreadable, ())
        reconciled = restarted.apply(self.request("reconcile"))
        self.assertTrue(reconciled.ok, reconciled.code)


class Dispatch(_Base):
    """A blocked lane stays blocked; the others go on (the S1b carry)."""

    def seed_incident(self, lane="s1/a"):
        import json as _json
        import incidents_migrate
        source = self.db.parent / "incidents.json"
        source.write_text(_json.dumps({
            "schema": "bvh.incidents/v1",
            "incidents": [{"id": "INC-1", "lane": lane, "target": "w.jsonl",
                           "rules": ["aws-access-key-id"], "status": "open",
                           "opened_at": "2026-12-22T10:00:00",
                           "opened_by": "lead", "channel": "seed"}]}),
            encoding="utf-8")
        incidents_migrate.import_json(self.ledger.connection())

    def test_a_blocked_lane_is_named_and_another_lane_goes_on(self):
        self.seed_incident("s1/a")
        commands = self.commands_on(incidents_dir=self.db.parent)
        answer = commands.apply(self.request("next", payload={"items": [
            {"id": "a-work", "lane": "s1/a", "gated": True},
            {"id": "b-work", "lane": "s1/b", "gated": True}]}))
        self.assertTrue(answer.ok, answer.code)
        self.assertEqual(answer.payload["action"]["id"], "b-work")
        self.assertEqual(answer.payload["blocked"][0]["lane"], "s1/a")
        self.assertIn("INC-1", answer.payload["blocked"][0]["incidents"])


class SameId(_Base):
    def test_another_body_under_one_id_is_refused(self):
        first = self.request("next", rid="R-fixed", payload={"items": []})
        self.commands.apply(first)
        other = self.request("reconcile", rid="R-fixed")
        with self.assertRaises(state_commands.CommandsRefused) as caught:
            self.commands.apply(other)
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)


if __name__ == "__main__":
    unittest.main()
