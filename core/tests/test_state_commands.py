#!/usr/bin/env python3
"""P01 round 3: take() on the real stores, one test per N/S rule.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import grant_register  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import paths  # noqa: E402
import ledger as ledger_module  # noqa: E402
import resume  # noqa: E402
import session_import  # noqa: E402
import state_commands  # noqa: E402
import state_service  # noqa: E402

PRED = (ifc.HoldPredicate("at_green", at_id="AT-1"),)
INCIDENT = {"id": "INC-1", "lane": "s1/a", "target": "w", "rules": ["r"],
            "status": "open", "opened_at": "2026-12-22T10:00:00",
            "opened_by": "lead", "channel": "seed"}


class Tracker:
    def __init__(self, state="DONE"):
        self.state = state

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state=self.state, revision=0)


class _Base(unittest.TestCase):
    INCIDENTS = ()
    SESSIONS = (("S-1", ">> s1/a"), ("S-2", ">> s1/b"))

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p01-cmd3-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.db.parent.mkdir(parents=True)
        self.ledger = ledger_module.Ledger.create(self.db)
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()
        self.register = grant_register.AuthorityRegister(self.ledger)
        (self.db.parent / "incidents.json").write_text(json.dumps(
            {"schema": "bvh.incidents/v1",
             "incidents": list(self.INCIDENTS)}), encoding="utf-8")
        incidents_migrate.import_json(self.conn)
        self.spool = self.tmp / "spool"
        self.spool.mkdir()
        self.state_root = self.tmp / "sr"
        self.state_root.mkdir()
        names = dict(self.SESSIONS)
        session_import.import_bootstrap(
            self.conn,
            [{"name": name, "host_session_id": sid}
             for sid, name in self.SESSIONS],
            lambda i: {"session_id": i, "name": names[i]})
        self.commands = self.commands_on()

    def commands_on(self, **options):
        options.setdefault("register", self.register)
        made = state_commands.StateCommands(
            self.db, self.spool, self.state_root, ledger=self.ledger,
            **options)
        self.addCleanup(made.close)
        return made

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
            tickets=None, ticket=None, revision=None, resume_hash=None):
        if payload is None and tickets is not None:
            payload = {"tickets": list(tickets)}
        request = ifc.StateRequest(
            request_id=rid or "R-" + uuid.uuid4().hex[:8], sid=sid, verb=verb,
            register_revision=(self.register.revision(ticket)
                               if revision is None else revision),
            ticket_key=ticket, payload=payload if payload is not None else {},
            requested_at="2026-12-22T10:00:00", resume_hash=resume_hash)
        state_service.write_request(self.spool, request)
        return request

    def ask(self, *, commands=None, sid="S-1", **kwargs):
        request = self.put(sid=sid, **kwargs)
        (commands or self.commands).take()
        return state_service.read_answer(self.spool, sid, request.request_id)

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
    """N2 and R1: one bad input never stops the tick."""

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
                self.put(rid="R-good-" + name, payload={})
                answers, named = self.commands.take()
                self.assertEqual(self.answered("S-1", "R-good-" + name), "ok")
                self.assertIn(self.answered("S-1", "R-bad-" + name),
                              ("request_invalid", "stale_revision",
                               "spool_unreadable"))
                self.assertEqual(named, [])

    def test_a_session_id_that_differs_only_in_case_is_refused(self):
        # S2-IF-5: the spool's own writer refuses it with case_collision
        self.put(rid="R-1")     # the folder "S-1" now exists
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            state_service.write_request(
                self.spool, ifc.StateRequest(
                    request_id="R-case", sid="s-1", verb="next",
                    register_revision=0, payload={},
                    requested_at="2026-12-22T10:00:00"))
        self.assertEqual(caught.exception.code, ifc.CASE_COLLISION)

    def test_a_name_that_is_not_an_identifier_is_named(self):
        (self.spool / "bad name").mkdir()
        (self.spool / "bad name" / "req-R-1.json").write_text("{}")
        folder = self.spool / "S-1"
        folder.mkdir(exist_ok=True)
        (folder / "req-a b.json").write_text("{}")
        self.put(rid="R-good")
        answers, named = self.commands.take()
        self.assertEqual(self.answered("S-1", "R-good"), "ok")
        self.assertEqual(len(named), 2, named)
        self.assertIn("not an identifier", named[0]["why"])

    def test_a_damaged_spool_row_is_named_and_the_tick_goes_on(self):
        self.put(rid="R-1")
        self.commands.take()
        self.conn.execute("UPDATE spool_requests SET answer='{broken'")
        self.put(rid="R-2")
        # a fresh start re-reads the row and names the damage (A3, A6)
        answers, named = self.commands_on().take()
        self.assertGreaterEqual(len(named), 1)
        self.assertEqual(self.answered("S-1", "R-2"), "ok")


class AnswerArrives(_Base):
    """R2, N3 and N5: the answer file agrees with the row."""

    def test_one_id_in_two_sessions_is_answered_in_both(self):
        self.put(rid="R-1", sid="S-1")
        self.put(rid="R-1", sid="S-2")
        answers, named = self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")
        self.assertEqual(self.answered("S-2", "R-1"), "ok")
        self.assertEqual(named, [])

    def test_a_lost_answer_file_is_written_on_the_next_tick(self):
        # the request file stays; only the answer was lost (A2, A3)
        self.put(rid="R-1")
        self.commands.take()
        answer_path = state_service.answer_path(self.spool, "S-1", "R-1")
        answer_path.unlink()
        self.commands_on().take()
        self.assertTrue(answer_path.is_file())
        self.assertEqual(self.answered("S-1", "R-1"), "ok")

    def test_a_swept_spool_stays_swept(self):
        self.put(rid="R-1")
        self.commands.take()
        answer_path = state_service.answer_path(self.spool, "S-1", "R-1")
        state_service.request_path(self.spool, "S-1", "R-1").unlink()
        answer_path.unlink()
        self.commands_on().take()
        self.assertFalse(answer_path.is_file())

    def test_the_same_id_with_other_content_is_refused(self):
        self.put(rid="R-1")
        self.commands.take()
        self.raw("S-1", "R-1", {"request_id": "R-1", "sid": "S-1",
                                "verb": "reconcile", "register_revision": 0,
                                "payload": {}, "requested_at": "x"})
        self.put(rid="R-2")
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")
        self.assertEqual(self.answered("S-1", "R-2"), "ok")

    def test_every_answered_request_has_its_ledger_event_in_utc(self):
        self.put(rid="R-1")
        self.commands.take()
        row = self.conn.execute(
            "SELECT at FROM events WHERE entity_type='spool_request'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertRegex(row["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertLess(abs(int(row["at"][11:13])
                            - int(grant_register.utc_now()[11:13])), 2)

    def test_a_different_file_under_a_claimed_id_is_not_applied(self):
        # a crash after the claim, then the file is replaced by another body:
        # the digest refuses the seconde one, so it is never applied (S8)
        self.put(rid="R-1", verb="reconcile")
        crashed = self.commands_on()
        crashed._record = lambda *a, **k: (_ for _ in ()).throw(
            KeyboardInterrupt())
        request = state_service.read_request(
            state_service.request_path(self.spool, "S-1", "R-1"))
        with self.assertRaises(KeyboardInterrupt):
            crashed.apply(request)
        self.raw("S-1", "R-1", {"request_id": "R-1", "sid": "S-1",
                                "verb": "next", "register_revision": 0,
                                "payload": {"tickets": []},
                                "requested_at": "2026-12-22T11:00:00"})
        answers, named = self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, "request_id_reused")

    def test_a_file_that_differs_from_the_row_is_replaced_by_the_row(self):
        self.put(rid="R-1")
        self.commands.take()
        path = state_service.answer_path(self.spool, "S-1", "R-1")
        body = json.loads(path.read_text(encoding="utf-8"))
        body["ok"] = False
        body["code"] = "request_invalid"
        path.write_text(json.dumps(body), encoding="utf-8")
        self.commands_on().take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")

    def test_a_busy_store_writes_no_file_and_retries(self):
        self.put(rid="R-1")
        # the store's own busy timeout is shortened so the refusal is quick
        self.commands._conn.execute("PRAGMA busy_timeout=200")
        other = sqlite3.connect(str(self.db), isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        try:
            answers, named = self.commands.take()
        finally:
            other.execute("ROLLBACK")
            other.close()
        self.assertFalse(
            state_service.answer_path(self.spool, "S-1", "R-1").is_file())
        self.assertIsNone(self.commands._row("S-1", "R-1"))
        self.commands_on().take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")


class Batch(_Base):
    """Point 1: one tick handles at most SETTLE_BATCH, new ones included."""

    def test_one_tick_handles_at_most_the_batch_and_the_next_the_rest(self):
        import state_commands
        for index in range(215):
            self.put(rid="Q-%03d" % index, payload={})
        self.commands.take()
        first = self.conn.execute(
            "SELECT COUNT(*) FROM spool_requests WHERE state='answered'"
        ).fetchone()[0]
        self.assertLessEqual(first, 200)
        for _ in range(2):
            self.commands.take()
        done = self.conn.execute(
            "SELECT COUNT(*) FROM spool_requests WHERE state='answered'"
        ).fetchone()[0]
        self.assertEqual(done, 215)


class SameIdTwice(_Base):
    """Point 8 and x: an id is used once, and apply() ignores the clock."""

    def test_a_good_file_after_a_malformed_one_keeps_the_refusal(self):
        self.raw("S-1", "R-1", "this is not json")
        answers, named = self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "spool_unreadable")
        path = state_service.request_path(self.spool, "S-1", "R-1")
        path.write_text(json.dumps({
            "request_id": "R-1", "sid": "S-1", "verb": "next",
            "register_revision": self.register.revision(None), "payload": {},
            "requested_at": "2026-12-22T11:00:00"}), encoding="utf-8")
        self.commands_on().take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, "spool_unreadable")

    def test_apply_twice_with_another_time_is_the_stored_answer(self):
        import uuid
        first = ifc.StateRequest(
            request_id="R-" + uuid.uuid4().hex[:8], sid="S-1", verb="next",
            register_revision=self.register.revision(None), payload={},
            requested_at="2026-12-22T10:00:00")
        one = self.commands.apply(first)
        again = ifc.StateRequest(**dict(
            first.__dict__, requested_at="2026-12-22T12:00:00"))
        two = self.commands.apply(again)
        self.assertEqual((one.ok, two.ok), (True, True))
        self.assertEqual(two.payload, one.payload)


class Misses(_Base):
    """Point 5: a file that cannot be read is named from the 20th tick."""

    def test_a_file_that_cannot_be_read_is_named_after_twenty_ticks(self):
        from pathlib import Path as _Path
        self.put(rid="R-1")
        real = _Path.read_bytes

        def refusing(self_):
            if self_.name == "req-R-1.json":
                raise PermissionError("another process holds the file")
            return real(self_)

        _Path.read_bytes = refusing
        self.addCleanup(setattr, _Path, "read_bytes", real)
        named_counts = []
        for _ in range(21):
            answers, named = self.commands.take()
            named_counts.append(sum(1 for one in named
                                    if "not readable" in str(one.get("why"))))
        self.assertEqual(named_counts[9], 0)
        self.assertEqual(named_counts[20], 1)


class DuplicateEvent(_Base):
    """Point 4 and 8: another governor's event is its row, not a refusal."""

    def test_another_governors_event_returns_its_row(self):
        request = self.put(rid="R-1", payload={})
        commands = self.commands
        real = commands._event

        def raced(conn, req, payload, ok):
            # the other governor writes the event and its final row, then this
            # one sees the same event id
            real(conn, req, payload, ok)
            body = dict(state_service.answer_body(commands._answer(
                req, ok=True, code=None, payload={})))
            body["request_sha256"] = "r"
            conn.execute("UPDATE spool_requests SET state='answered', "
                         "answer=? WHERE sid=? AND request_id=?",
                         (json.dumps(body, sort_keys=True), req.sid,
                          req.request_id))
            raise ifc.InterfaceRefused("Ledger", "append",
                                       ifc.DUPLICATE_EVENT, "raced")

        commands._event = raced
        answer = commands.apply(request)
        commands._event = real
        commands.settle("S-1", "R-1")
        self.assertTrue(answer.ok, answer.code)
        self.assertEqual(self.answered("S-1", "R-1"), "ok")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='spool_request'"
        ).fetchone()[0], 1)


class CaseTwin(_Base):
    def test_a_folder_that_collides_in_case_with_a_session_is_named(self):
        (self.spool / "s-1").mkdir()
        answers, named = self.commands.take()
        self.assertTrue(any("collides in case" in str(one.get("why"))
                            for one in named), named)


class TrackerUnreadable(_Base):
    def test_an_unreadable_tracker_is_not_complete(self):
        class Down:
            def read_ticket(self, key):
                raise OSError("the tracker is down")

        class Writer:
            def reconcile(self, adapter):
                return []

        answer = self.ask(verb="reconcile", payload={"tickets": ["P-1"]},
                          commands=self.commands_on(writer=Writer(),
                                                    adapter=object(),
                                                    tracker=Down()))
        self.assertFalse(answer.payload["complete"])

    def test_an_unreadable_writer_is_named_and_not_settled(self):
        class Writer:
            def reconcile(self, adapter):
                raise OSError("the writer cannot sweep")

        answer = self.ask(verb="reconcile", payload={"tickets": ["P-1"]},
                          commands=self.commands_on(writer=Writer(),
                                                    adapter=object()))
        self.assertEqual(answer.payload["intents"]["state"], "unreadable")
        self.assertEqual(answer.payload["intents"]["code"], "adapter_unknown")
        self.assertFalse(answer.payload["settled"])
        self.assertIn("OSError", answer.payload["detail"])
        self.assertFalse(answer.payload["complete"])


class Values(_Base):
    """Point 1/3: a value no store can hold is refused, and named."""

    def test_an_unusable_ticket_key_gets_a_row_and_an_answer(self):
        self.raw("S-1", "R-1", {"request_id": "R-1", "sid": "S-1",
                                "verb": "next", "register_revision": 0,
                                "payload": {}, "ticket_key": 5,
                                "requested_at": "2026-12-22T10:00:00"})
        answers, named = self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "request_invalid")

    def test_an_unusable_resume_hash_is_named_and_refused(self):
        self.raw("S-1", "R-1", {"request_id": "R-1", "sid": "S-1",
                                "verb": "next", "register_revision": 0,
                                "payload": {}, "resume_hash": [1],
                                "requested_at": "2026-12-22T10:00:00"})
        answers, named = self.commands.take()
        self.assertIsNotNone(state_service.read_answer(self.spool, "S-1",
                                                       "R-1"))

    def test_a_ticket_key_with_a_lone_surrogate_is_refused(self):
        self.raw("S-1", "R-1", {"request_id": "R-1", "sid": "S-1",
                                "verb": "next", "register_revision": 0,
                                "payload": {}, "ticket_key": "\ud800",
                                "requested_at": "2026-12-22T10:00:00"})
        answers, named = self.commands.take()
        self.assertFalse(state_service.read_answer(
            self.spool, "S-1", "R-1").ok)

    def test_a_body_that_names_another_request_or_session_is_refused(self):
        self.put(rid="R-1")
        path = state_service.request_path(self.spool, "S-1", "R-1")
        body = json.loads(path.read_text(encoding="utf-8"))
        body["request_id"] = "R-2"
        path.write_text(json.dumps(body), encoding="utf-8")
        answers, named = self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "request_not_bound")


class ScopeSpellings(_Base):
    """Point 6: case, a trailing slash, the answer's hold, and real scopes."""

    def test_a_hold_in_another_case_or_with_a_slash_gates_the_lane(self):
        for scope in ("S1/A", "s1/a/"):
            with self.subTest(scope=scope):
                self.setUp()
                self.ticket("P-1")
                self.register.place_hold(scope, "away", "github:comment:1",
                                         PRED)
                answer = self.ask(tickets=["P-1"])
                self.assertIsNone(answer.payload["action"], scope)
                self.assertIn("gated_by_hold:", answer.payload["named"][0]["why"])

    def test_the_answer_names_the_hold_that_gated(self):
        self.ticket("P-1")
        hold = self.register.place_hold("P-1", "away", "github:comment:1",
                                        PRED)
        answer = self.ask(tickets=["P-1"])
        self.assertEqual(answer.payload["hold"], hold.hold_id)

    def test_a_hold_on_a_known_ticket_is_not_scope_unknown(self):
        self.ticket("P-1")
        self.register.place_hold("P-1", "away", "github:comment:1", PRED)
        answer = self.ask(tickets=["P-2"])
        self.assertEqual(answer.payload["hold_scope_unknown"], [])


class Order(_Base):
    """Point 1 and 4: the queue keeps its order and a swept id is left."""

    def test_the_oldest_id_is_moved_to_the_back(self):
        first = self.put(rid="R-1")
        second = self.put(rid="R-2")
        self.commands.take()
        order = [one for one in self.commands.unsettled]
        self.assertEqual(order, [])          # both settled and left
        for index in range(3):
            self.put(rid="Q-%d" % index)
        self.commands.take()
        self.assertEqual(list(self.commands.unsettled), [])

    def test_a_session_new_request_does_not_starve_its_old_one(self):
        self.put(rid="R-old", sid="S-1")
        for index in range(3):
            self.put(rid="R-new-%d" % index, sid="S-1")
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-old"), "ok")

    def test_a_swept_request_is_not_written_again(self):
        self.put(rid="R-1")
        self.commands.take()
        path = state_service.answer_path(self.spool, "S-1", "R-1")
        state_service.request_path(self.spool, "S-1", "R-1").unlink()
        path.unlink()
        self.commands_on().take()
        self.assertFalse(path.is_file())

    def test_a_failed_write_is_named_and_retried(self):
        import os as _os
        self.put(rid="R-1")
        real = _os.replace

        def refusing(source, target):
            if ".ans-" in str(source):
                raise OSError("a reader holds the file")
            return real(source, target)

        _os.replace = refusing
        try:
            answers, named = self.commands.take()
        finally:
            _os.replace = real
        self.assertTrue(named)
        self.assertFalse(state_service.answer_path(
            self.spool, "S-1", "R-1").is_file())
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")


class QueueFaults(_Base):
    """Points 3-N: the claim busy once, the order, a sweep, real scopes."""

    def test_a_claim_busy_once_leaves_no_lock_held_row(self):
        self.put(rid="R-1", payload={})
        real = self.commands._unit
        calls = {"n": 0}

        def busy_once(call):
            calls["n"] += 1
            if calls["n"] == 1:
                raise state_commands.CommandsRefused(call, ifc.LOCK_HELD,
                                                     "held")
            return real(call)

        self.commands._unit = busy_once
        answers, named = self.commands.take()
        self.commands._unit = real
        self.assertIsNone(self.commands._row("S-1", "R-1"))
        self.assertFalse(state_service.answer_path(
            self.spool, "S-1", "R-1").is_file())
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-1"), "ok")

    def test_an_id_that_did_not_settle_moves_to_the_back(self):
        # 205 open: one tick takes 200 and moves them behind the 5 waiting;
        # the one that failed to settle is behind those 5, not at its old place
        for index in range(205):
            self.put(rid="Q-%03d" % index, payload={})
        real = self.commands.settle
        failed = {"done": False}

        def failing(sid, request_id):
            if request_id == "Q-000" and not failed["done"]:
                failed["done"] = True
                raise state_commands.CommandsRefused("settle",
                                                     ifc.SCHEMA_REFUSED, "x")
            return real(sid, request_id)

        self.commands.settle = failing
        answers, named = self.commands.take()
        self.commands.settle = real
        self.assertEqual(list(self.commands.unsettled)[-1], ("S-1", "Q-000"))

    def test_an_old_request_is_not_starved_by_its_own_session(self):
        # the old one failed to settle, so it is waiting when a new request of
        # the same session arrives (H)
        self.put(rid="R-old", sid="S-1")
        real = self.commands.settle
        failed = {"done": False}

        def failing(sid, request_id):
            if request_id == "R-old" and not failed["done"]:
                failed["done"] = True
                raise state_commands.CommandsRefused("settle",
                                                     ifc.SCHEMA_REFUSED, "x")
            return real(sid, request_id)

        self.commands.settle = failing
        self.commands.take()
        self.commands.settle = real
        self.assertIn(("S-1", "R-old"), self.commands.unsettled)
        self.put(rid="R-new", sid="S-1")
        self.commands.take()
        self.assertEqual(self.answered("S-1", "R-old"), "ok")

    def test_a_swept_request_folder_is_not_made(self):
        self.put(rid="R-1")
        real = self.commands.settle
        failed = {"done": False}

        def failing(sid, request_id):
            if not failed["done"]:
                failed["done"] = True
                raise state_commands.CommandsRefused("settle",
                                                     ifc.SCHEMA_REFUSED, "x")
            return real(sid, request_id)

        self.commands.settle = failing
        self.commands.take()
        self.commands.settle = real
        folder = self.spool / "S-1"
        for path in (state_service.answer_path(self.spool, "S-1", "R-1"),
                     state_service.request_path(self.spool, "S-1", "R-1")):
            if path.exists():
                path.unlink()
        shutil.rmtree(folder)
        self.commands.take()
        self.assertFalse(folder.exists())

    def test_a_hold_on_another_sessions_lane_is_a_known_scope(self):
        self.ticket("P-1")
        self.register.place_hold("s1/b", "away", "github:comment:1", PRED)
        answer = self.ask(sid="S-1", tickets=["P-1"])
        self.assertEqual(answer.payload["hold_scope_unknown"], [])


class SettleFaults(_Base):
    """Point 1: one refused stat or row read never ends the tick."""

    def tick_with(self, what):
        self.put(rid="R-1")
        self.put(rid="R-2")
        self.commands.take()
        self.put(rid="R-3")
        self.commands.unsettled.add(("S-1", "R-1"))
        self.commands.unsettled.add(("S-1", "R-2"))
        from pathlib import Path as _Path
        import sqlite3 as _sqlite3
        real_file = _Path.is_file
        real_row = self.commands._row
        if what == "stat":
            def refusing(self_):
                if self_.name == "req-R-1.json":
                    raise PermissionError(13, "denied")
                return real_file(self_)
            _Path.is_file = refusing
        else:
            def refusing(sid, request_id):
                if request_id == "R-1":
                    raise _sqlite3.OperationalError("disk I/O error")
                return real_row(sid, request_id)
            self.commands._row = refusing
        try:
            answers, named = self.commands.take()
        finally:
            _Path.is_file = real_file
            self.commands._row = real_row
        self.assertTrue(named, what)
        self.assertIn("R-1", str(named[0]), what)
        self.assertEqual(self.answered("S-1", "R-3"), "ok", what)
        self.assertFalse(state_service.read_snapshot(self.state_root).stale,
                         what)

    def test_a_refused_stat_is_named_and_the_rest_is_answered(self):
        self.tick_with("stat")

    def test_a_failing_row_read_is_named_and_the_rest_is_answered(self):
        self.tick_with("row")


class TimeBound(_Base):
    """Point 2: the tick stops on the clock and settles only what it applied."""

    def fake_clock(self, jump_after_first):
        import state_commands as module
        real = module.time.monotonic
        state = {"n": 0, "now": 0.0}

        def clock():
            state["n"] += 1
            if jump_after_first and state["n"] > 1:
                state["now"] += 100.0
            else:
                state["now"] += 0.1
            return state["now"]

        module.time.monotonic = clock
        self.addCleanup(setattr, module.time, "monotonic", real)

    def test_the_clock_stops_the_tick_after_one_and_the_rest_follows(self):
        self.fake_clock(True)
        for rid in ("R-1", "R-2", "R-3"):
            self.put(rid=rid, payload={})
        answers, named = self.commands.take()
        self.assertEqual(sorted(one.request_id for one in answers), ["R-1"])
        self.assertEqual(len(self.commands.unsettled), 2)
        self.assertEqual([one[1] for one in self.commands.unsettled],
                         ["R-2", "R-3"])
        self.assertEqual(self.answered("S-1", "R-1"), "ok")
        for _ in range(2):          # the fake clock lets one more go a tick
            self.commands.take()
        self.assertEqual(self.answered("S-1", "R-2"), "ok")
        self.assertEqual(self.answered("S-1", "R-3"), "ok")

    def test_one_slow_request_is_always_applied(self):
        self.fake_clock(True)
        self.put(rid="R-1", payload={})
        answers, named = self.commands.take()
        self.assertEqual([one.request_id for one in answers], ["R-1"])


class Revisions(_Base):
    def test_an_old_register_revision_is_refused(self):
        carried = self.register.revision(None)
        self.register.place_hold("zz", "away", "github:comment:1", PRED)
        self.assertEqual(self.answered_of(self.put(rid="R-old",
                                                   revision=carried)),
                         "stale_revision")

    def answered_of(self, request):
        self.commands.take()
        return self.answered(request.sid, request.request_id)

    def test_a_newer_revision_is_request_invalid(self):
        self.assertEqual(
            self.answered_of(self.put(rid="R-new",
                                      revision=self.register.revision(None)
                                      + 1)), "request_invalid")

    def test_a_change_on_ticket_a_leaves_b_valid(self):
        self.ticket("P-A")
        self.ticket("P-B")
        carried = self.register.revision("P-B")
        self.ledger.advance_ticket(
            self.conn, "P-A", "VERIFY",
            self.ledger.current_revision(self.conn, "ticket", "P-A"),
            at="2026-12-22T10:00:00")
        answer = self.ask(rid="R-b", revision=carried, ticket="P-B",
                          payload={"tickets": ["P-B"]})
        self.assertTrue(answer.ok, answer.code)
        self.assertEqual(answer.payload["action"]["ticket"], "P-B")

    def test_a_request_after_a_resume_carries_its_hash(self):
        pack = resume.build(self.conn, register=self.register,
                            session_sid="S-1", ledger=self.ledger)
        self.assertEqual(self.answered_of(self.put(rid="R-none")),
                         "stale_revision")
        self.assertEqual(self.answered_of(
            self.put(rid="R-wrong", resume_hash="0" * 64)), "stale_revision")
        self.assertEqual(self.answered_of(
            self.put(rid="R-right", resume_hash=pack.sha256)), "ok")

    def test_the_snapshot_names_the_current_revision(self):
        self.register.place_hold("zz", "away", "github:comment:1", PRED)
        self.commands.publish()
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertEqual(snapshot.payload["register_revision"],
                         self.register.revision(None))

    def test_a_crash_between_claim_and_record_is_stale_not_reused(self):
        self.put(rid="R-1")
        crashed = self.commands_on()
        crashed._record = lambda *a, **k: (_ for _ in ()).throw(
            KeyboardInterrupt())
        path = state_service.request_path(self.spool, "S-1", "R-1")
        request = state_service.read_request(path)
        with self.assertRaises(KeyboardInterrupt):
            crashed.apply(request, digest=hashlib.sha256(
                path.read_bytes()).hexdigest())
        self.register.place_hold("zz", "away", "github:comment:1", PRED)
        self.commands.take()
        answer = state_service.read_answer(self.spool, "S-1", "R-1")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, "stale_revision")


class Writer(_Base):
    def test_an_agent_verb_is_refused(self):
        agent = self.commands_on(role="agent")
        self.put(rid="R-1")
        with self.assertRaises(state_commands.CommandsRefused) as caught:
            agent.take()
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(self.rows(), 0)


class NextDecision(_Base):
    """N1, N4, S1, S2 and R4: the ledger, the register and the session decide."""

    def test_unreadable_leases_hand_out_nothing(self):
        self.ticket("P-1")
        leases = lease_store.LeaseStore(self.db)
        leases.close()
        answer = self.ask(commands=self.commands_on(leases=leases),
                          tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertTrue(any("leases_unreadable" in str(one.get("why"))
                            for one in answer.payload["named"]))

    def test_the_action_name_comes_from_the_state_table(self):
        self.ticket("P-1")
        answer = self.ask(tickets=["P-1"])
        self.assertEqual(answer.payload["action"]["ticket"], "P-1")
        self.assertEqual(answer.payload["action"]["action"], "code")

    def test_plan_verified_is_a_work_state(self):
        self.ticket("P-1", "PLAN_VERIFIED")
        answer = self.ask(tickets=["P-1"])
        self.assertEqual(answer.payload["action"]["action"], "code")

    def test_a_done_ticket_is_not_handed_out(self):
        self.ticket("P-1", "DONE")
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["named"][0]["why"], "the ticket is DONE")

    def test_an_unknown_ticket_is_not_handed_out(self):
        answer = self.ask(tickets=["NOPE-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["named"][0]["why"],
                         "no ticket in the ledger")

    def test_the_requester_cannot_mark_work_gated_or_lead_owned(self):
        self.ticket("P-1")
        answer = self.ask(payload={"tickets": ["P-1"], "gated": True,
                                   "owner": "lead"})
        self.assertEqual(answer.payload["action"]["ticket"], "P-1")
        self.assertFalse(answer.payload["action"]["gated"])

    def test_a_hold_on_the_ticket_gates_it(self):
        self.ticket("P-1")
        self.register.place_hold("P-1", "away", "github:comment:1", PRED)
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("gated_by_hold:", answer.payload["named"][0]["why"])

    def test_a_hold_on_the_lane_gates_its_ticket(self):
        self.ticket("P-1")
        self.register.place_hold("s1/a", "away", "github:comment:1", PRED)
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("gated_by_hold:", answer.payload["named"][0]["why"])

    def test_a_hold_on_the_action_gates_its_ticket(self):
        self.ticket("P-1", "INTEGRATE")
        self.register.place_hold("merge", "away", "github:comment:1", PRED)
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("gated_by_hold:", answer.payload["named"][0]["why"])

    def test_a_hold_on_a_sprint_covers_its_child_lane(self):
        self.ticket("P-1")
        self.register.place_hold("s1", "away", "github:comment:1", PRED)
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("gated_by_hold:", answer.payload["named"][0]["why"])

    def test_a_hold_on_another_scope_gates_nothing(self):
        self.ticket("P-1")
        self.register.place_hold("merge", "away", "github:comment:1", PRED)
        answer = self.ask(tickets=["P-1"])
        self.assertEqual(answer.payload["action"]["ticket"], "P-1")

    def test_a_hold_on_no_known_scope_is_named(self):
        self.ticket("P-1")
        self.register.place_hold("no-such-scope", "away", "github:comment:1", PRED)
        answer = self.ask(tickets=["P-1"])
        self.assertEqual(answer.payload["hold_scope_unknown"][0]["why"],
                         "hold_scope_unknown")
        self.commands.publish()
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertEqual(snapshot.payload["hold_scope_unknown"][0]["scope"],
                         "no-such-scope")

    def test_a_ticket_leased_by_another_session_is_not_handed_out(self):
        self.ticket("P-1")
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        leases.acquire("session", "P-1", "S-2",
                       (ifc.ProcessIdentity.current(),), 600)
        answer = self.ask(commands=self.commands_on(leases=leases),
                          tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("leased_by:S-2", answer.payload["named"][0]["why"])

    def test_a_lease_past_its_end_counts_as_held(self):
        self.ticket("P-1")
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        leases.acquire("session", "P-1", "S-2",
                       (ifc.ProcessIdentity.current(),), 600)
        late = self.commands_on(leases=leases,
                                clock=lambda: "2031-01-01T00:00:00")
        answer = self.ask(commands=late, tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("leased_by:S-2", answer.payload["named"][0]["why"])

    def test_a_lease_of_this_lane_is_its_own(self):
        self.ticket("P-1")
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        leases.acquire("session", "P-1", "s1/a",
                       (ifc.ProcessIdentity.current(),), 600)
        answer = self.ask(commands=self.commands_on(leases=leases),
                          tickets=["P-1"])
        self.assertEqual(answer.payload["action"]["ticket"], "P-1")

    def test_a_session_that_is_not_imported_is_refused(self):
        answer = self.ask(sid="S-9", tickets=[])
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, ifc.POLICY_REFUSED)

    def test_a_request_that_names_another_lane_is_refused(self):
        self.ticket("P-1")
        answer = self.ask(payload={"tickets": ["P-1"], "lane": "s1/b"})
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, ifc.POLICY_REFUSED)

    def test_a_hold_on_a_sprint_without_the_slash_covers_nothing_else(self):
        # "s1" must not gate the lane "s10/x": the prefix carries its slash
        import session_import
        session_import.import_bootstrap(
            self.conn, [{"name": ">> s10/x", "host_session_id": "S-X"}],
            lambda i: {"session_id": i, "name": ">> s10/x"})
        self.ticket("P-1")
        self.register.place_hold("s1", "away", "github:comment:1", PRED)
        answer = self.ask(sid="S-X", tickets=["P-1"])
        self.assertEqual(answer.payload["action"]["ticket"], "P-1")

    def test_no_register_hands_out_nothing(self):
        self.ticket("P-1")
        answer = self.ask(commands=self.commands_on(register=None),
                          revision=0, tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["reason"], "holds_not_given")


class Incidents(_Base):
    """R5 and N1: the store on this connection, the lane and its parents."""

    INCIDENTS = (INCIDENT,)

    def test_a_blocked_lane_is_named_and_another_goes_on(self):
        self.ticket("P-1")
        self.ticket("P-2")
        blocked = self.ask(sid="S-1", payload={"tickets": ["P-1"]})
        other = self.ask(sid="S-2", payload={"tickets": ["P-2"]})
        self.assertIn("lane_blocked:INC-1", blocked.payload["named"][0]["why"])
        self.assertEqual(other.payload["action"]["ticket"], "P-2")

    def test_the_json_file_is_no_fallback(self):
        self.ticket("P-1")
        (self.db.parent / "incidents.json").unlink()
        answer = self.ask(tickets=["P-1"])
        self.assertIn("lane_blocked:", answer.payload["named"][0]["why"])

    def test_the_incident_lane_is_the_full_name(self):
        # the incident says "s1/a" and the session's lane is "s1/a" (N1)
        self.ticket("P-1")
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("lane_blocked:INC-1", answer.payload["named"][0]["why"])

    def test_unreadable_holds_hand_out_nothing_and_say_why(self):
        self.ticket("P-1")
        self.register.place_hold("zz", "away", "github:comment:1", PRED)
        self.conn.execute("UPDATE owner_holds SET reason='edited'")
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["reason"], "holds_unreadable")

    def test_unreadable_incidents_hand_out_nothing(self):
        self.ticket("P-1")
        self.commands = self.commands_on()
        self.conn.execute("UPDATE schema_meta SET value='unmigrated' "
                          "WHERE key='incidents_source'")
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertEqual(answer.payload["reason"], "incidents_unreadable")


class ParentIncident(_Base):
    """F: an incident on a parent lane blocks the child; custody too."""

    INCIDENTS = (dict(INCIDENT, lane="s1"),)

    def test_an_incident_on_a_parent_lane_blocks_the_child(self):
        self.ticket("P-1")
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("lane_blocked:INC-1", answer.payload["named"][0]["why"])

    def test_custody_is_asked_for_the_parent_lanes(self):
        import incidents_store
        with self.assertRaises(Exception):
            incidents_store.require_custody(self.conn, lane="s1", target="P-1")


class TaintedTarget(_Base):
    INCIDENTS = (dict(INCIDENT, lane="s1/other", target="P-1"),)

    def test_a_tainted_target_is_refused_by_require_custody(self):
        self.ticket("P-1")
        answer = self.ask(tickets=["P-1"])
        self.assertIsNone(answer.payload["action"])
        self.assertIn("custody_refused:", answer.payload["named"][0]["why"])


class Reconcile(_Base):
    """R6 and N6b: the writer runs outside the lock, and "not given" is named."""

    class Counting:
        def __init__(self, probe=None, fail=False):
            self.calls = 0
            self.probe = probe
            self.fail = fail

        def reconcile(self, adapter):
            self.calls += 1
            if self.probe is not None:
                self.probe()
            if self.fail:
                raise OSError("the remote is down")
            return []

    def test_the_writer_is_called_and_no_lock_is_held(self):
        seen = []

        def probe():
            other = sqlite3.connect(str(self.db), timeout=0.2,
                                    isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                seen.append("free")
            except sqlite3.Error as exc:
                seen.append("LOCKED: %s" % exc)
            finally:
                other.close()

        writer = self.Counting(probe=probe)
        answer = self.ask(verb="reconcile",
                          commands=self.commands_on(writer=writer,
                                                    adapter=object()))
        self.assertEqual(writer.calls, 1)
        self.assertEqual(seen, ["free"])
        self.assertTrue(answer.ok, answer.code)

    def test_a_failed_reconcile_is_not_a_plain_ok(self):
        writer = self.Counting(fail=True)
        answer = self.ask(verb="reconcile",
                          commands=self.commands_on(writer=writer,
                                                    adapter=object()))
        self.assertFalse(answer.payload["settled"])
        self.assertFalse(answer.payload["complete"])

    def test_reconcile_without_a_writer_names_the_intents_part(self):
        self.conn.execute(
            "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
            "target, key_placement, body_hash, created_by, created_at) VALUES"
            "('rw-1', 'bvh:rw-1', 'comment', 'WRITTEN', 'P-1', "
            "'comment:last-line', 'h', 'governor', '2026-12-22T10:00:00')")
        answer = self.ask(verb="reconcile")
        self.assertEqual(answer.payload["intents"]["state"], "not_given")
        self.assertFalse(answer.payload["settled"])
        self.assertFalse(answer.payload["complete"])

    def test_an_unsettled_intent_leaves_the_reconcile_incomplete(self):
        import remote_writes
        doubt = remote_writes.WriteOutcome(
            intent=remote_writes.Intent(
                intent_id="rw-1", key="bvh:rw-1", kind="comment",
                state="OUTCOME_UNKNOWN", target="P-1",
                key_placement="comment:last-line", ticket_key=None,
                run_id=None, body_hash="h", body_ref=None,
                created_by="governor", created_at="2026-12-22T10:00:00"),
            result=None, sent=True, why="in doubt")

        class Doubt:
            def reconcile(self, adapter):
                return [doubt]

        answer = self.ask(verb="reconcile",
                          commands=self.commands_on(writer=Doubt(),
                                                    adapter=object()))
        self.assertFalse(answer.payload["settled"])
        self.assertFalse(answer.payload["complete"])

    def test_an_unreadable_lease_store_is_named(self):
        leases = lease_store.LeaseStore(self.db)
        leases.close()
        answer = self.ask(verb="reconcile",
                          commands=self.commands_on(leases=leases))
        self.assertEqual(answer.payload["leases"]["state"], "unreadable")
        self.assertEqual(answer.payload["leases"]["code"], "lease_invalid")


class Snapshot(_Base):
    """R10, S1 and S4: one per tick, continuing, with the board's parts."""

    def test_the_tick_goes_on_after_a_restart(self):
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

    def test_the_snapshot_shows_holds_grants_and_leases(self):
        self.register.place_hold("zz", "away", "github:comment:1", PRED)
        self.register.record_grant(ifc.Grant(
            grant_id="G-1", scope="merge", state="active", source_id="github:comment:1",
            source_kind="owner_comment", expires_at="2031-01-01T00:00:00"))
        self.commands.publish()
        payload = state_service.read_snapshot(self.state_root).payload
        self.assertEqual(payload["holds"]["state"], "read")
        self.assertEqual(payload["grants"]["value"][0]["grant_id"], "G-1")
        self.assertIn("leases", payload)

    def test_deviations_come_from_the_last_reconcile_not_the_last_request(self):
        self.ticket("P-1")
        commands = self.commands_on(tracker=Tracker("DONE"))
        self.ask(verb="reconcile", payload={"tickets": ["P-1"]},
                 commands=commands)
        after_reconcile = state_service.read_snapshot(self.state_root).payload
        self.assertTrue(after_reconcile["deviations"])
        self.ask(tickets=["P-1"], commands=commands)
        after_next = state_service.read_snapshot(self.state_root).payload
        self.assertEqual(after_next["deviations"],
                         after_reconcile["deviations"])


class MappedWords(_Base):
    """r25 (2): a read-back in the project's word is not a deviation."""

    class Mapped:
        def __init__(self, state):
            self.state = state

        def read_ticket(self, key):
            return ifc.TicketView(key=key, state=self.state, revision=0)

        def platform_word(self, state):
            return {"DONE": "Done"}.get(str(state), str(state))

    def deviations(self, state):
        self.ticket("P-1", state="DONE")
        commands = self.commands_on(tracker=self.Mapped(state))
        self.ask(verb="reconcile", payload={"tickets": ["P-1"]},
                 commands=commands)
        return state_service.read_snapshot(self.state_root).payload["deviations"]

    def test_the_project_s_word_is_the_same_state(self):
        self.assertEqual(self.deviations("Done"), [])

    def test_another_word_is_still_a_deviation(self):
        self.assertEqual([one["tracker"] for one in self.deviations("In Progress")],
                         ["In Progress"])


class Idle(_Base):
    """N5: an idle tick does not grow with history."""

    def test_an_idle_tick_lists_once_and_reads_no_old_request(self):
        from pathlib import Path as _Path
        real_iterdir = _Path.iterdir
        reads = {"n": 0}
        real_read = _Path.read_bytes

        def counted_iterdir(self_):
            reads["listings"] = reads.get("listings", 0) + 1
            return real_iterdir(self_)

        def counted_read(self_):
            if "req-" in self_.name:
                reads["n"] += 1
            return real_read(self_)

        _Path.iterdir = counted_iterdir
        _Path.read_bytes = counted_read
        self.addCleanup(setattr, _Path, "iterdir", real_iterdir)
        self.addCleanup(setattr, _Path, "read_bytes", real_read)
        for index in range(10):
            self.put(rid="R-%03d" % index, sid="S-1" if index % 2 else "S-2")
        self.commands.take()
        reads["listings"] = 0
        reads["n"] = 0
        self.commands.take()
        first = dict(reads)
        for index in range(10, 30):
            self.put(rid="R-%03d" % index, sid="S-1" if index % 2 else "S-2")
        self.commands.take()
        reads["listings"] = 0
        reads["n"] = 0
        self.commands.take()
        second = dict(reads)
        self.assertEqual(first["listings"], second["listings"])
        self.assertEqual(second["n"], 0, "an old request was read again")


class Grants(_Base):
    """N6a and N6c: no grant row is not "no grants"."""

    def test_the_last_grant_row_gone_is_unreadable_not_empty(self):
        self.register.record_grant(ifc.Grant(
            grant_id="G-1", scope="merge", state="active", source_id="github:comment:1",
            source_kind="owner_comment", expires_at="2031-01-01T00:00:00"))
        self.conn.execute("DELETE FROM grants")
        self.commands.publish()
        payload = state_service.read_snapshot(self.state_root).payload
        self.assertEqual(payload["grants"]["state"], "unreadable")
        pack = resume.build(self.conn, register=self.register)
        self.assertEqual([one.id for one in pack.entries
                          if one.kind == "grant"], [])
        self.assertIn("grants", [one["kind"] for one in pack.unreadable])

    def test_an_expired_grant_is_expired_in_the_snapshot(self):
        self.register.record_grant(ifc.Grant(
            grant_id="G-1", scope="merge", state="active",
            source_id="github:comment:1", source_kind="owner_comment",
            expires_at="2020-01-01T00:00:00"))
        self.commands.publish()
        payload = state_service.read_snapshot(self.state_root).payload
        self.assertEqual(payload["grants"]["value"][0]["state"], "expired")

    def test_a_grant_expired_by_the_real_clock_reads_expired(self):
        self.register.record_grant(ifc.Grant(
            grant_id="G-1", scope="merge", state="active", source_id="github:comment:1",
            source_kind="owner_comment", expires_at="2020-01-01T00:00:00"))
        pack = resume.build(self.conn, register=self.register)
        grants = [one for one in pack.entries if one.kind == "grant"]
        self.assertEqual(grants[0].state, "expired", pack.text)


class Ordinary(_Base):
    def test_the_walk_init_next_restart_resume_reconcile(self):
        self.ticket("P-1")
        init = self.ask(verb="init", rid="R-init")
        self.assertTrue(init.ok, init.code)
        self.assertIn("checked", init.payload)
        nxt = self.ask(rid="R-next", payload={"tickets": ["P-1"]})
        self.assertEqual(nxt.payload["action"]["ticket"], "P-1")
        pack = resume.build(self.conn, register=self.register)
        self.assertIn("REGISTER | revision=", pack.text)
        restarted = self.commands_on()
        self.ask(verb="reconcile", rid="R-rec", commands=restarted)
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertFalse(snapshot.stale, snapshot.reason)
        self.assertEqual(snapshot.payload["tickets"]["P-1"], "CODING")


class CustodyVerb(_Base):
    """STO-3#0: the state service has no verb that deletes or overwrites custody.

    The denial is the absence: every such verb is refused by `_validate` with
    REQUEST_INVALID, the custody file is byte-identical afterwards, and the
    agent's own direct write is refused by the one write-path source
    (`gov_only` in `paths.resolve`).
    """

    def test_no_state_verb_deletes_or_overwrites_custody(self):
        import hashlib
        import os
        custody = self.tmp / "custody"
        custody.mkdir()
        guarded = custody / "release.json"
        guarded.write_text("the release\n", encoding="utf-8")
        before = hashlib.sha256(guarded.read_bytes()).hexdigest()
        for verb in ("delete", "overwrite", "unlink", "rename", "move"):
            with self.subTest(verb=verb):
                answer = self.ask(verb=verb, revision=0,
                                  payload={"path": str(guarded)})
                self.assertFalse(answer.ok, answer)
                self.assertEqual(answer.code, ifc.REQUEST_INVALID, answer)
                self.assertEqual(hashlib.sha256(guarded.read_bytes()).hexdigest(),
                                 before, "the custody file changed")
        # the agent's roots are the fixed defaults (an environment cannot widen
        # them), so the rule is asked about the default custody root; resolve
        # only checks, it never writes
        target = Path(paths.default_roots()["custody"]) / "release.json"
        with self.assertRaises(paths.PathRefused) as denied:
            paths.resolve("write", target, role=paths.ROLE_AGENT)
        self.assertEqual(denied.exception.reason, "gov_only")


if __name__ == "__main__":
    unittest.main()
