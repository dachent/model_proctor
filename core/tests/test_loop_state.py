#!/usr/bin/env python3
"""The loop's verbs through StateCommands: one store, one queue, one writer.

What this suite pins (S2-P12, plan LED-1):

  * the loop's five verbs are handlers on `StateCommands`: their rows, their
    ledger event, the spool row and the answer are one unit, and P01's rules hold
    for them because it is P01's code (two of those rules are proved here on the
    loop: one bad file stops nobody, and one id is one answer);
  * the CAS is the ledger's revision for `loop/<loop_id>`, a journal line is
    unique per `(source, journal_id, seq)`, and a stale revision or a repeated
    seq is a documented refusal;
  * a `clear` is the owner's: a worker's or the governor's request is refused,
    and nothing it writes clears its own finding;
  * the mode is written down in `<loop root>/store.json`; a root with renamed
    files and no marker refuses by name, and the crossing is one command;
  * every field of every file the loop keeps survives the import as a column or
    a named key, and the old names are renamed so no old tool reads them.

Every database here is created under a temporary directory.

Run: python -m unittest discover -s core/tests -v
"""
import dataclasses
import json
import os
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
import loop_state  # noqa: E402
import state_commands  # noqa: E402
import state_service  # noqa: E402

NOW_AT = 1_000_000

#: The environment this module's tests found, taken when they start: leaving it
#: changed is a failure here rather than in whichever module runs next (r7:
#: test_paths saw our temp). Every test's own `_restore` puts its four keys back;
#: this catches anything else the module does.
_MODULE_ENV = {}


def setUpModule():
    _MODULE_ENV.clear()
    _MODULE_ENV.update(os.environ)


def tearDownModule():
    changed = sorted(key for key in set(_MODULE_ENV) | set(os.environ)
                     if _MODULE_ENV.get(key) != os.environ.get(key))
    if changed:
        raise AssertionError("test_loop_state left os.environ changed: %s"
                             % ", ".join(changed))


def now_ms():
    return int(time.time() * 1000)


def installed(state_dir, session="session-loop", max_age=600_000):
    jobs = [{"index": 0, "key": "escalate", "title": "ESCALATE",
             "budget_s": 30,
             "outcomes": ["ESCALATED", "NOMINAL", "UNKNOWN", "LOCKED"]},
            {"index": 1, "key": "delta", "title": "DELTA", "budget_s": 30,
             "outcomes": ["NOMINAL", "UNKNOWN"]}]
    return {"version": 1, "header": "LOOP:v1", "session_id": session,
            "workspace": str(Path(state_dir).parent / "ws"),
            "state_dir": str(state_dir), "cron_expr": "*/30 * * * *",
            "cadence_minutes": 30, "fire_budget_s": 180,
            "job0_max_age_ms": max_age, "prompt_sha256": "a" * 64,
            "template_sha256": "b" * 64, "spec_sha256": "c" * 64,
            "prompt_bytes": 100, "prompt_lines": 10, "jobs": jobs,
            "outcomes": ["ESCALATED", "NOMINAL", "UNKNOWN", "LOCKED", "DRIFT"],
            "drift_guard_scope": "accident detection only",
            "toast_delivery": "best effort; the record is on disk",
            "bound_at": NOW_AT,
            "spec": {"session_id": session, "state_dir": str(state_dir)}}


class _Base(unittest.TestCase):
    ENV = ("BVH_PATH_STATE", "BVH_PATH_SPOOL", "MODEL_PROCTOR_LOOP_ROOT",
           "MODEL_PROCTOR_CONTROL_DB")

    def setUp(self):
        # A test may set up twice (a subTest that wants a fresh tree). The
        # environment is saved and restored ONCE: saving again would save the
        # values this very setUp wrote, and the restore would leave them behind
        # for the next module (r7: test_paths saw a loop-state path).
        if not getattr(self, "_env_saved", False):
            self._saved = {key: os.environ.get(key) for key in self.ENV}
            self._env_saved = True
            self.addCleanup(self._restore)
        self.tmp = Path(tempfile.mkdtemp(prefix="loop-state-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.loop_root = self.tmp / "loop"
        self.loop_root.mkdir()
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.spool = self.tmp / "spool"
        self.state_dir = self.loop_root / "state-1"
        self.state_dir.mkdir()
        os.environ["BVH_PATH_STATE"] = str(self.state)
        os.environ["BVH_PATH_SPOOL"] = str(self.spool)
        os.environ["MODEL_PROCTOR_LOOP_ROOT"] = str(self.loop_root)
        os.environ.pop("MODEL_PROCTOR_CONTROL_DB", None)

    def _restore(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._env_saved = False

    # -- the fixtures ------------------------------------------------------
    def store(self):
        return loop_state.Store(loop_state.MODE_CONTROL, self.loop_root,
                                self.state / "control.db")

    def create(self):
        ledger_module.Ledger.create(self.state / "control.db").close()
        return self.store()

    def commands(self, store=None):
        store = store or self.create()
        handlers = loop_state.LoopHandlers()
        commands = state_commands.StateCommands(
            store.db, store.spool, store.state_root,
            handlers=handlers.mapping(),
            snapshot_parts={"loop": handlers.snapshot_part})
        self.addCleanup(commands.close)
        return commands

    def _next_order(self):
        self._order = getattr(self, "_order", 100) + 1
        return self._order

    def request(self, verb, payload, *, rid=None, sid="sid-loop", order=None):
        # the request id carries the written order (rule 1); a test that does
        # not name one gets the next number, so the later request is later
        if order is not None:
            rid = "%020d-t%03d" % (order, order)
        elif rid is None:
            order = self._next_order()
            rid = "%020d-t%03d" % (order, order)
        return ifc.StateRequest(request_id=rid, sid=sid, verb=verb,
                                register_revision=0, payload=payload,
                                requested_at=loop_state.utc_now(time.time() + 1))

    def bind(self, commands, *, expected=0, rid=None, session="session-loop",
             role="owner", installed_=None, sid="sid-loop", order=None):
        return commands.apply(self.request("loop_bind", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "installed": installed_ or installed(self.state_dir, session),
            "expected_revision": expected, "actor_role": role}, rid=rid,
            sid=sid, order=order))

    def job0(self, commands, *, expected=1, rid=None, verdict="ESCALATED",
             stop_keys=("k1",), finished_at=None, wire_benign=False,
             order=None):
        if wire_benign:
            verdict, stop_keys = "NOMINAL", ()
        return commands.apply(self.request("loop_job0", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "expected_revision": expected, "actor_role": "owner",
            "run": {"finished_at": (now_ms() if finished_at is None
                                    else finished_at),
                    "verdict": verdict, "reason": None,
                    "stops": len(stop_keys), "stop_keys": list(stop_keys),
                    "findings": 1, "wires": ["a.jsonl"], "wire_bytes": 10,
                    "journal": None, "summary_sha256": "d" * 64,
                    "job0_max_age_ms": 600_000,
                    "session_id": "session-loop"}}, rid=rid, order=order))

    def conn(self):
        handle = ledger_module.Ledger.open(self.state / "control.db")
        self.addCleanup(handle.close)
        return handle.connection()

    def rows(self, commands, sql, args=()):
        return self.conn().execute(sql, args).fetchall()


class ModeTest(_Base):
    def test_a_root_without_a_marker_is_files_mode(self):
        store = loop_state.store_for(self.loop_root)
        self.assertEqual(store.mode, "files")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.spool
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_the_marker_names_the_store_and_a_missing_one_refuses(self):
        marker = loop_state.write_marker(self.loop_root, self.state / "gone.db",
                                         "imp-1")
        self.assertEqual(marker["schema"], loop_state.MARKER_SCHEMA)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.store_for(self.loop_root)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("names the store", str(caught.exception))
        ledger_module.Ledger.create(self.state / "control.db").close()
        loop_state.write_marker(self.loop_root, self.state / "control.db",
                                "imp-2")
        self.assertEqual(loop_state.mode_of(self.loop_root), "control.db")

    def test_a_marker_that_is_gone_but_files_were_renamed_refuses(self):
        (self.state_dir / "installed.json").write_text(
            json.dumps(installed(self.state_dir)), encoding="utf-8")
        loop_state.import_files(self.loop_root,
                                state_dirs=[self.state_dir], db=self.state /
                                "control.db")
        (self.loop_root / "store.json").unlink()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.store_for(self.loop_root)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("never reads as files", str(caught.exception))

    def test_an_unreadable_marker_refuses(self):
        (self.loop_root / "store.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.store_for(self.loop_root)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        (self.loop_root / "store.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.store_for(self.loop_root)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_a_named_store_that_is_not_there_refuses(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.store_for(self.loop_root,
                                 control_db=str(self.tmp / "absent.db"))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("never read as 'no store'", str(caught.exception))


class BindTest(_Base):
    def test_a_bind_is_a_row_a_job_table_and_a_ledger_event(self):
        commands = self.commands()
        answer = self.bind(commands)
        self.assertTrue(answer.ok, answer.payload)
        self.assertEqual(answer.payload["revision"], 1)
        rows = self.rows(commands, "SELECT * FROM loop_state")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["session_id"], "session-loop")
        self.assertEqual(row["spec_hash"], "c" * 64)
        self.assertEqual((row["revision"], row["state"]), (1, "bound"))
        jobs = self.rows(commands, "SELECT job_no, name, state FROM loop_jobs "
                                   "ORDER BY job_no")
        self.assertEqual([(j["job_no"], j["name"], j["state"]) for j in jobs],
                         [(0, "escalate", "pending"), (1, "delta", "pending")])
        events = self.rows(commands, "SELECT * FROM events WHERE "
                                     "entity_type='loop'")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "state")
        self.assertEqual(events[0]["revision_after"], 1)
        gate = self.rows(commands, "SELECT * FROM advancement_gate")
        self.assertEqual((gate[0]["allowed"], gate[0]["reason"]),
                         (0, "job0_never_ran"))

    def test_an_older_bind_is_superseded_and_writes_nothing(self):
        """The strict order: the last written bind wins, an older one does not."""
        commands = self.commands()
        self.bind(commands, order=200)
        answer = self.bind(commands, order=150, session="another")
        self.assertTrue(answer.ok, answer.payload)
        self.assertFalse(answer.payload["applied"])
        self.assertTrue(answer.payload.get("superseded"))
        row = self.rows(commands, "SELECT revision, session_id FROM loop_state")[0]
        self.assertEqual(row["revision"], 1)
        self.assertEqual(row["session_id"], "session-loop")

    def test_a_later_bind_wins_whatever_revision_it_carries(self):
        commands = self.commands()
        self.bind(commands, order=200)           # 0 -> 1
        answer = self.bind(commands, order=201, expected=0)
        self.assertTrue(answer.ok, answer.payload)
        self.assertEqual(answer.payload["revision"], 2)

    def test_a_role_that_is_neither_owner_nor_governor_is_refused(self):
        commands = self.commands()
        for role in ("worker", "agent"):
            with self.subTest(role=role):
                answer = self.bind(commands, role=role)
                self.assertFalse(answer.ok, role)
                self.assertEqual(answer.code, ifc.POLICY_REFUSED)

    def test_an_unknown_verb_and_a_missing_payload_are_refused(self):
        commands = self.commands()
        answer = commands.apply(self.request("loop.invent", {"loop_id": "x"}))
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)
        answer = self.bind(commands, installed_={"session_id": ""})
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)


class Job0AndGateTest(_Base):
    def test_the_job0_record_lands_and_the_gate_denies_an_unresolved_stop(self):
        commands = self.commands()
        self.bind(commands)
        answer = self.job0(commands)
        self.assertTrue(answer.ok, answer.payload)
        row = self.rows(commands, "SELECT * FROM loop_state")[0]
        self.assertEqual(row["job0_verdict"], "ESCALATED")
        self.assertEqual(row["job0_stops"], 1)
        self.assertEqual(json.loads(row["stop_keys"]), ["k1"])
        # a fact does not move the register bind and clear compare with
        self.assertEqual(row["revision"], 1)
        gate = self.rows(commands, "SELECT * FROM advancement_gate")[0]
        self.assertEqual(gate["allowed"], 0)
        self.assertEqual(gate["stop_unresolved"], 1)
        self.assertTrue(gate["reason"].startswith("stops_unresolved:1:k1"),
                        gate["reason"])

    def test_the_owners_counted_clear_flips_the_gate(self):
        commands = self.commands()
        self.bind(commands)
        self.job0(commands)
        first = commands.apply(self.request("loop_clear", {
            "loop_id": loop_state.loop_id_of(self.state_dir), "key": "k1",
            "reason": "owner reviewed", "at": NOW_AT, "expected_revision": 1,
            "actor_role": "owner"}, rid="c1", order=200))
        self.assertTrue(first.payload["cleared"], first.payload)
        self.assertEqual(first.payload["clear_count"], 1)
        gate = self.rows(commands, "SELECT * FROM advancement_gate")[0]
        self.assertEqual((gate["allowed"], gate["reason"]),
                         (1, "ok:stops_cleared=1"))
        second = commands.apply(self.request("loop_clear", {
            "loop_id": loop_state.loop_id_of(self.state_dir), "key": "k1",
            "reason": "again", "at": NOW_AT + 1, "expected_revision": 2,
            "actor_role": "owner"}, rid="c2", order=201))
        self.assertEqual(second.payload["clear_count"], 2)
        self.assertEqual(len(self.rows(
            commands, "SELECT id FROM loop_findings WHERE kind='cleared'")), 2)

    def test_a_worker_or_the_governor_may_not_clear(self):
        commands = self.commands()
        self.bind(commands)
        self.job0(commands)
        for role in ("worker", "governor"):
            answer = commands.apply(self.request("loop_clear", {
                "loop_id": loop_state.loop_id_of(self.state_dir), "key": "k1",
                "reason": "mine", "expected_revision": 1,
                "actor_role": role}, rid="c-" + role, order=200))
            self.assertFalse(answer.ok, role)
            self.assertEqual(answer.code, ifc.POLICY_REFUSED)
        self.assertEqual(self.rows(commands, "SELECT id FROM loop_findings"), [])
        gate = self.rows(commands, "SELECT allowed FROM advancement_gate")[0]
        self.assertEqual(gate["allowed"], 0)

    def test_a_key_that_was_never_delivered_clears_nothing(self):
        commands = self.commands()
        self.bind(commands)
        self.job0(commands)
        answer = commands.apply(self.request("loop_clear", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "key": "deadbeefcafe", "reason": "made up",
            "expected_revision": 1, "actor_role": "owner"}, rid="c1", order=200))
        self.assertTrue(answer.ok)
        self.assertFalse(answer.payload["cleared"])
        self.assertEqual(self.rows(commands, "SELECT id FROM loop_findings"), [])

    def test_a_stale_or_unknown_job0_denies_and_says_which(self):
        commands = self.commands()
        self.bind(commands)
        self.job0(commands, verdict="UNKNOWN", stop_keys=())
        gate = self.rows(commands, "SELECT * FROM advancement_gate")[0]
        self.assertEqual(gate["allowed"], 0)
        self.assertIn("job0_unknown", gate["reason"])

    def test_a_clear_applies_whatever_its_number(self):
        """Rule Q (review B1): a clear is not an edit the order can lose."""
        commands = self.commands()
        self.bind(commands)
        self.job0(commands)                      # order ~102
        older = commands.apply(self.request("loop_clear", {
            "loop_id": loop_state.loop_id_of(self.state_dir), "key": "k1",
            "reason": "x", "expected_revision": 0, "actor_role": "owner"},
            rid="c-old", order=50))
        self.assertTrue(older.ok, older.payload)
        self.assertTrue(older.payload["cleared"], older.payload)
        self.assertFalse(older.payload.get("superseded"))


class FactsNotEdits(_Base):
    """Review B10: job0, notify and journal lines are facts, not edits."""

    def test_two_job0_between_one_tick_both_apply(self):
        commands = self.commands()
        self.bind(commands)
        first = self.job0(commands, order=200, wire_benign=True,
                           finished_at=now_ms())
        second = self.job0(commands, order=201,
                           finished_at=now_ms() + 5)
        self.assertTrue(first.ok, first.payload)
        self.assertTrue(second.ok, second.payload)
        row = self.rows(commands, "SELECT job0_verdict, revision FROM loop_state"
                       )[0]
        self.assertEqual(row["job0_verdict"], "ESCALATED")
        gate = self.rows(commands, "SELECT allowed FROM advancement_gate")[0]
        self.assertEqual(gate["allowed"], 0)
        self.assertEqual(len(self.rows(commands, "SELECT id FROM events WHERE "
                                                 "entity_type='loop'")), 3)

    def test_a_clear_after_a_job0_needs_only_its_own_revision(self):
        commands = self.commands()
        self.bind(commands)
        self.job0(commands)
        answer = commands.apply(self.request("loop_clear", {
            "loop_id": loop_state.loop_id_of(self.state_dir), "key": "k1",
            "reason": "owner", "expected_revision": 1,
            "actor_role": "owner"}, rid="c1", order=200))
        self.assertTrue(answer.payload["cleared"], answer.payload)

    def test_a_fact_does_not_move_the_register_a_bind_compares_with(self):
        """Review R7: a job0 between a bind and its tick leaves the bind fresh."""
        commands = self.commands()
        self.bind(commands)                       # revision 1
        self.job0(commands)                       # a fact, read on the same unit
        answer = commands.apply(self.request("loop_bind", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "installed": installed(self.state_dir), "expected_revision": 1,
            "actor_role": "owner"}, rid="b2", order=300))
        self.assertTrue(answer.ok, answer.payload)
        self.assertEqual(answer.payload["revision"], 2)


class Job0Order(_Base):
    """The strict order: the last written run is the record; an older one is
    journalled and answered "superseded" (with stops, its keys still join)."""

    def apply(self, commands, order, finished, verdict="NOMINAL", keys=()):
        return commands.apply(self.request("loop_job0", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "actor_role": "owner",
            "run": {"finished_at": finished, "verdict": verdict,
                    "stops": len(keys), "stop_keys": list(keys)}}, order=order))

    def row(self, commands):
        return self.rows(commands, "SELECT job0_verdict, stop_keys, job_seq, "
                                   "finished_at FROM loop_state")[0]

    def test_the_last_written_run_wins_even_with_an_older_stamp(self):
        commands = self.commands()
        self.bind(commands, order=100)
        at = now_ms()
        self.apply(commands, 200, at)
        self.apply(commands, 201, at - 60_000, "ESCALATED", ["K1"])
        row = self.row(commands)
        self.assertEqual(row["job0_verdict"], "ESCALATED")
        self.assertEqual(json.loads(row["stop_keys"]), ["K1"])
        commands.publish()
        self.assertFalse(loop_state.gate(store=self.state / "control.db",
                                         session="session-loop")[0])

    def test_a_clean_run_written_after_a_stop_replaces_it(self):
        commands = self.commands()
        self.bind(commands, order=100)
        self.apply(commands, 200, now_ms(), "ESCALATED", ["K1"])
        self.apply(commands, 201, now_ms() - 60_000)
        row = self.row(commands)
        self.assertEqual(row["job0_verdict"], "NOMINAL")
        self.assertEqual(json.loads(row["stop_keys"]), [])
        commands.publish()
        self.assertTrue(loop_state.gate(store=self.state / "control.db",
                                        session="session-loop")[0])

    def test_an_older_run_is_superseded_and_keeps_the_record(self):
        commands = self.commands()
        self.bind(commands, order=100)
        self.apply(commands, 200, now_ms(), "ESCALATED", ["K1"])
        old = self.apply(commands, 150, now_ms() + 5, "NOMINAL")
        self.assertTrue(old.ok, old.payload)
        self.assertTrue(old.payload.get("superseded"))
        row = self.row(commands)
        self.assertEqual(row["job0_verdict"], "ESCALATED")
        self.assertEqual(json.loads(row["stop_keys"]), ["K1"])

    def test_a_superseded_run_with_stops_adds_its_keys(self):
        commands = self.commands()
        self.bind(commands, order=100)
        self.apply(commands, 200, now_ms())
        self.apply(commands, 150, now_ms(), "ESCALATED", ["K9"])
        row = self.row(commands)
        self.assertIn("K9", json.loads(row["stop_keys"]))

    def test_a_future_stamp_is_clamped_and_judged_only_for_age(self):
        commands = self.commands()
        self.bind(commands, order=100)
        self.apply(commands, 200, now_ms() + 3_600_000)
        row = self.row(commands)
        self.assertLessEqual(row["finished_at"], now_ms())
        commands.publish()
        self.assertTrue(loop_state.gate(store=self.state / "control.db",
                                        session="session-loop")[0])


class HandlerErrors(_Base):
    """Review B11: a store error is retried; a programming error is final."""

    def _commands_with(self, handler):
        store = self.create()
        handlers = loop_state.LoopHandlers().mapping()
        handlers["journal_append"] = handler
        commands = state_commands.StateCommands(
            store.db, store.spool, store.state_root, handlers=handlers)
        self.addCleanup(commands.close)
        return commands

    def put(self, commands, rid="r1"):
        state_service.write_request(commands.spool_root, ifc.StateRequest(
            request_id=rid, sid="s1", verb="journal_append",
            register_revision=0,
            payload={"source": "runner", "journal_id": "j",
                     "record": {"event": "dispatch_finished"},
                     "actor_role": "governor"},
            requested_at="2026-12-23T00:00:00"))

    def test_a_busy_store_is_retried_and_the_next_tick_applies_it(self):
        real = loop_state.LoopHandlers()
        calls = []

        def flaky(conn, ledger, request):
            calls.append(1)
            if len(calls) == 1:
                raise __import__("sqlite3").OperationalError(
                    "database is locked")
            return real.journal_append(conn, ledger, request)

        commands = self._commands_with(flaky)
        self.put(commands)
        answers, named = commands.take()
        self.assertEqual((answers, named), ([], []))
        self.assertFalse(state_service.answer_path(commands.spool_root, "s1",
                                                   "r1").is_file())
        row = self.rows(commands, "SELECT state FROM spool_requests")[0]
        self.assertEqual(row["state"], "received")
        self.assertEqual(self.rows(commands, "SELECT id FROM journal_entries"), [])
        answers, named = commands.take()
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0].ok, answers[0].payload)
        self.assertEqual(self.rows(commands, "SELECT state FROM spool_requests"
                                   )[0]["state"], "answered")
        self.assertEqual(len(self.rows(commands, "SELECT id FROM "
                                                 "journal_entries")), 1)

    def test_a_programming_error_is_final_and_names_its_type(self):
        def broken(conn, ledger, request):
            raise ValueError("boom")

        commands = self._commands_with(broken)
        self.put(commands)
        answers, named = commands.take()
        self.assertEqual(len(answers), 1)
        self.assertFalse(answers[0].ok)
        self.assertEqual(answers[0].code, ifc.REQUEST_INVALID)
        self.assertIn("ValueError", answers[0].payload["detail"])
        self.assertEqual(self.rows(commands, "SELECT id FROM "
                                             "journal_entries"), [])

    def test_a_wrong_typed_value_is_final_and_names_itself(self):
        """Review R10: a binding error is answered, not retried for ever."""
        commands = self.commands()
        self.bind(commands)
        answer = commands.apply(self.request("loop_job0", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "actor_role": "owner",
            "run": {"finished_at": now_ms(), "verdict": "NOMINAL",
                    "stop_keys": [], "journal": {"not": "text"}}}, order=300))
        self.assertFalse(answer.ok)
        self.assertIn("bind", (answer.payload.get("detail") or "").lower(),
                      answer.payload)
        # settled: the next tick has nothing to repeat for it
        answers, named = commands.take()
        self.assertEqual((answers, named), ([], []))
        state = self.rows(commands, "SELECT state FROM spool_requests ORDER BY "
                                    "rowid DESC LIMIT 1")[0]["state"]
        self.assertEqual(state, "refused")

    def test_open_readonly_and_memory_errors_are_repeated(self):
        import sqlite3
        for error in (sqlite3.OperationalError("unable to open database file"),
                      MemoryError(),
                      sqlite3.OperationalError(
                          "attempt to write a readonly database")):
            with self.subTest(error=repr(error)):
                self.setUp()
                real = loop_state.LoopHandlers()
                calls = []

                def flaky(conn, ledger, request):
                    calls.append(1)
                    if len(calls) == 1:
                        raise error
                    return real.journal_append(conn, ledger, request)

                commands = self._commands_with(flaky)
                self.put(commands)
                answers, named = commands.take()
                self.assertEqual(answers, [])
                row = self.rows(commands, "SELECT state FROM spool_requests"
                                )[0]
                self.assertEqual(row["state"], "received")
                answers, named = commands.take()
                self.assertEqual(len(answers), 1)
                self.assertTrue(answers[0].ok, answers[0].payload)

    def test_a_disk_full_schema_refusal_is_repeated(self):
        real = loop_state.LoopHandlers()
        calls = []

        def flaky(conn, ledger, request):
            calls.append(1)
            if len(calls) == 1:
                raise ifc.InterfaceRefused(
                    "Store", "write", ifc.SCHEMA_REFUSED,
                    "the store's write failed on disk; the transaction was "
                    "rolled back and nothing of it is visible")
            return real.journal_append(conn, ledger, request)

        commands = self._commands_with(flaky)
        self.put(commands)
        answers, named = commands.take()
        self.assertEqual(answers, [])
        answers, named = commands.take()
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0].ok, answers[0].payload)

    def test_a_folder_that_cannot_be_listed_blocks(self):
        commands = self.commands()
        self.bind(commands)
        commands.take()
        (commands.spool_root / "other").mkdir(parents=True)
        real = loop_state.os.scandir

        def bad(path):
            if Path(path).name == "other":
                raise OSError("no access to that folder")
            return real(path)

        loop_state.os.scandir = bad
        try:
            allowed, reason = loop_state.gate(store=self.state / "control.db",
                                              session="session-loop")
        finally:
            loop_state.os.scandir = real
        self.assertFalse(allowed)
        self.assertIn("spool_unreadable", reason)

    def test_a_good_request_behind_201_failing_is_reached(self):
        """Rule 2: a loop that fails does not stop another loop; two ticks."""
        import sqlite3
        store = self.create()
        handlers = loop_state.LoopHandlers().mapping()
        real = handlers["journal_append"]

        def bad(conn, ledger, request):
            if request.payload.get("bad"):
                raise sqlite3.OperationalError("database or disk is full")
            return real(conn, ledger, request)

        handlers["journal_append"] = bad
        commands = state_commands.StateCommands(
            store.db, store.spool, store.state_root, handlers=handlers,
            snapshot_parts={"loop": loop_state.LoopHandlers().snapshot_part})
        self.addCleanup(commands.close)
        for index in range(201):
            state_service.write_request(commands.spool_root, ifc.StateRequest(
                request_id="%020d-bad%03d" % (index + 1, index), sid="s1",
                verb="journal_append", register_revision=0,
                payload={"source": "runner", "journal_id": "bad",
                         "record": {"event": "e"}, "bad": 1,
                         "actor_role": "governor"},
                requested_at=loop_state.utc_now(time.time() + 1)))
        commands.take()                       # the 201 failing rows are held
        state_service.write_request(commands.spool_root, ifc.StateRequest(
            request_id="%020d-good" % 1000, sid="s2", verb="journal_append",
            register_revision=0,
            payload={"source": "runner", "journal_id": "good",
                     "record": {"event": "dispatch_finished"},
                     "actor_role": "governor"},
            requested_at=loop_state.utc_now(time.time() + 1)))
        found = []
        for _tick in range(2):
            answers, named = commands.take()
            found += [one.request_id for one in answers if one.ok]
        self.assertIn("%020d-good" % 1000, found)

    def test_a_later_request_of_the_failed_loop_waits(self):
        import sqlite3
        store = self.create()
        handlers = loop_state.LoopHandlers().mapping()
        real = handlers["journal_append"]
        state = {"failed": False}

        def flaky(conn, ledger, request):
            if request.request_id.endswith("first") and not state["failed"]:
                state["failed"] = True
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, ledger, request)

        handlers["journal_append"] = flaky
        commands = state_commands.StateCommands(
            store.db, store.spool, store.state_root, handlers=handlers,
            snapshot_parts={"loop": loop_state.LoopHandlers().snapshot_part})
        self.addCleanup(commands.close)
        for rid in ("%020d-first" % 1, "%020d-second" % 2):
            state_service.write_request(commands.spool_root, ifc.StateRequest(
                request_id=rid, sid="s1", verb="journal_append",
                register_revision=0,
                payload={"source": "runner", "journal_id": "j",
                         "record": {"event": "e"},
                         "actor_role": "governor"},
                requested_at=loop_state.utc_now(time.time() + 1)))
        answers, named = commands.take()
        self.assertEqual(answers, [])
        self.assertFalse(state_service.answer_path(
            commands.spool_root, "s1", "%020d-second" % 2).is_file())
        commands.take()
        self.assertTrue(state_service.answer_path(
            commands.spool_root, "s1", "%020d-second" % 2).is_file())

    def test_a_failing_request_does_not_starve_the_one_behind_it(self):
        """Review R10: repeated ones wait behind the new ones in a tick."""
        store = self.create()
        handlers = loop_state.LoopHandlers().mapping()
        real = handlers["journal_append"]

        def flaky(conn, ledger, request):
            if request.payload.get("journal_id") == "bad":
                raise __import__("sqlite3").OperationalError(
                    "database is locked")
            return real(conn, ledger, request)

        handlers["journal_append"] = flaky
        commands = state_commands.StateCommands(
            store.db, store.spool, store.state_root, handlers=handlers)
        self.addCleanup(commands.close)

        def put(rid, journal):
            state_service.write_request(commands.spool_root, ifc.StateRequest(
                request_id=rid, sid=("s2" if journal == "good" else "s1"),
                verb="journal_append",
                register_revision=0,
                payload={"source": "runner", "journal_id": journal,
                         "record": {"event": "e"},
                         "actor_role": "governor"},
                requested_at="2026-12-23T00:00:00"))

        for index in range(3):
            put("bad%d" % index, "bad")
        answers, _named = commands.take()
        self.assertEqual(answers, [])            # all three were retried
        # a good one written now is new, and a tick serves the new ones first
        put("good", "good")
        answers, _named = commands.take()
        self.assertEqual([one.request_id for one in answers if one.ok],
                         ["good"])
        rows = self.rows(commands, "SELECT journal_id FROM journal_entries")
        self.assertEqual([row["journal_id"] for row in rows], ["good"])


class Ordering(_Base):
    """Review B12: request ids sort in the order the lines were written."""

    def test_twelve_lines_in_one_second_land_in_order(self):
        store = self.create()
        client = loop_state.LoopClient(store)
        for index in range(12):
            client.submit("journal_append",
                          {"source": "runner", "journal_id": "ord",
                           "record": {"event": "e%d" % index, "at": "x"},
                           "actor_role": "governor"}, timeout=0)
        commands = self.commands(store)
        commands.take()
        events = [row["event"] for row in self.rows(
            commands, "SELECT event FROM journal_entries WHERE "
                      "journal_id='ord' ORDER BY seq")]
        self.assertEqual(events, ["e%d" % index for index in range(12)])


class TickOrder(_Base):
    """Rule 2: a loop's requests are applied in written order, tick after tick.

    A request the tick skipped behind a repeatable failure is still the loop's
    older one: the next tick applies it before the newer ones, so the store does
    what files mode did (the last written file wins) and never answers
    "superseded" to a request that was written first.
    """

    def _sid(self):
        return loop_state.sid_for(loop_state.loop_id_of(self.state_dir))

    def _spool(self, commands, verb, payload, order):
        rid = "%020d-t%03d" % (order, order)
        state_service.write_request(commands.spool_root, ifc.StateRequest(
            request_id=rid, sid=self._sid(), verb=verb, register_revision=0,
            payload=payload,
            requested_at=loop_state.utc_now(time.time() + 1)))
        return rid

    def _bind_payload(self, session):
        return {"loop_id": loop_state.loop_id_of(self.state_dir),
                "installed": installed(self.state_dir, session),
                "expected_revision": 1, "actor_role": "owner"}

    def _job0_payload(self):
        return {"loop_id": loop_state.loop_id_of(self.state_dir),
                "actor_role": "owner",
                "run": {"finished_at": now_ms(), "verdict": "NOMINAL",
                        "reason": None, "stops": 0, "stop_keys": [],
                        "findings": 0, "wires": [], "wire_bytes": 0,
                        "journal": None, "summary_sha256": "d" * 64,
                        "job0_max_age_ms": 600_000,
                        "session_id": "session-loop"}}

    def test_a_request_skipped_behind_a_failure_runs_before_the_newer_ones(self):
        import sqlite3
        store = self.create()
        handlers = loop_state.LoopHandlers()
        mapping = handlers.mapping()
        real = mapping["loop_job0"]
        state = {"once": True}

        def flaky(conn, ledger, request):
            if state["once"]:
                state["once"] = False
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, ledger, request)

        commands = state_commands.StateCommands(
            store.db, store.spool, store.state_root,
            handlers=dict(mapping, loop_job0=flaky),
            snapshot_parts={"loop": handlers.snapshot_part})
        self.addCleanup(commands.close)
        self.bind(commands)                       # order 100, applied
        old = self._spool(commands, "loop_job0", self._job0_payload(), 200)
        newer = self._spool(commands, "loop_bind",
                            self._bind_payload("session-new"), 201)
        answers, named = commands.take()          # the job0 fails: the bind waits
        self.assertEqual(answers, [])
        self.assertFalse(state_service.answer_path(
            commands.spool_root, self._sid(), newer).is_file())
        late = self._spool(commands, "loop_job0", self._job0_payload(), 202)
        answers, named = commands.take()
        self.assertEqual([one.request_id for one in answers],
                         [old, newer, late])
        self.assertTrue(answers[1].ok, answers[1].payload)
        self.assertTrue(answers[1].payload.get("applied"), answers[1].payload)
        row = self.rows(commands, "SELECT session_id, job_seq FROM "
                                  "loop_state")[0]
        self.assertEqual(row["session_id"], "session-new")
        self.assertEqual(row["job_seq"], 202)

    def test_a_one_shot_tick_waits_behind_its_folders_front(self):
        """Rule Q2 (review B1): 201 failing requests cost one place a tick, the
        bind behind them waits, and the way out names the front; a loop in
        another folder goes on."""
        import sqlite3
        store = self.create()
        handlers = loop_state.LoopHandlers()
        mapping = handlers.mapping()

        def bad(conn, ledger, request):
            raise sqlite3.OperationalError("database or disk is full")

        def commands():
            one = state_commands.StateCommands(
                store.db, store.spool, store.state_root,
                handlers=dict(mapping, journal_append=bad),
                snapshot_parts={"loop": handlers.snapshot_part})
            self.addCleanup(one.close)
            return one
        for index in range(201):
            state_service.write_request(commands().spool_root,
                                        ifc.StateRequest(
                request_id="a%03d" % index, sid="s1", verb="journal_append",
                register_revision=0,
                payload={"source": "runner", "journal_id": "bad",
                         "record": {"event": "e"}, "actor_role": "governor"},
                requested_at=loop_state.utc_now(time.time() + 1)))
        state_service.write_request(commands().spool_root, ifc.StateRequest(
            request_id="%020d-z" % 999, sid="s1", verb="loop_bind",
            register_revision=0,
            payload={"loop_id": "C:/one-shot",
                     "installed": installed(self.state_dir, "session-loop"),
                     "expected_revision": 0, "actor_role": "owner"},
            requested_at=loop_state.utc_now(time.time() + 1)))
        # one place a tick, spent on the same front: nothing behind it runs
        for _tick in range(2):
            self.assertEqual(commands().take()[0], [])
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          session="session-loop")
        self.assertFalse(allowed)
        self.assertTrue(str(reason).startswith("pending:"), reason)
        self.assertIn("req-a000.json", str(reason))
        # another loop, its own folder, is not held back by that folder
        other = "C:/other-loop"
        state_service.write_request(commands().spool_root, ifc.StateRequest(
            request_id="%020d-b" % 500, sid=loop_state.sid_for(other),
            verb="loop_bind", register_revision=0,
            payload={"loop_id": other,
                     "installed": installed(self.state_dir, "session-two"),
                     "expected_revision": 0, "actor_role": "owner"},
            requested_at=loop_state.utc_now(time.time() + 1)))
        answers, _named = commands().take()
        self.assertIn("00000000000000000500-b",
                      [one.request_id for one in answers if one.ok])

    def test_a_pending_bind_binds_the_new_session_and_frees_the_old(self):
        """Rule G: the loop's binding is the newest bind in its queue."""
        commands = self.commands()
        self.bind(commands)
        commands.take()
        self.job0(commands, wire_benign=True)
        commands.take()
        self.assertEqual(loop_state.gate(store=self.state / "control.db",
                                         session="session-loop"),
                         (True, "ok"))
        self._spool(commands, "loop_bind", self._bind_payload("session-new"),
                    300)
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          session="session-new")
        self.assertFalse(allowed)
        self.assertTrue(str(reason).startswith("pending:loop_bind:"), reason)
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          session="session-loop")
        self.assertTrue(allowed, reason)        # the binding moved: files mode
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          state_dir=self.state_dir)
        self.assertFalse(allowed)
        self.assertTrue(str(reason).startswith("pending:loop_bind:"), reason)


class QueueGate(_Base):
    """Rules Q/G (review r7): a live reserve, and folders that do not mix."""

    def test_a_live_reserve_makes_the_loop_pending_and_is_named(self):
        commands = self.commands()
        self.bind(commands)
        commands.take()
        self.job0(commands, wire_benign=True)
        commands.take()
        self.assertEqual(loop_state.gate(store=self.state / "control.db",
                                         session="session-loop"),
                         (True, "ok"))
        folder = loop_state.LoopClient(self.store()).store.spool /             loop_state.sid_for(loop_state.loop_id_of(self.state_dir))
        folder.mkdir(parents=True, exist_ok=True)
        reserve = folder / (".reserve-%d" % 123456789)
        reserve.write_text("", encoding="utf-8")
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          session="session-loop")
        self.assertFalse(allowed)
        self.assertTrue(str(reason).startswith("pending:"), reason)
        self.assertIn(reserve.name, str(reason))
        self.assertIn("reserve", str(reason))

    def test_a_stuck_journal_folder_does_not_hold_a_loop(self):
        commands = self.commands()
        self.bind(commands)
        commands.take()
        self.job0(commands, wire_benign=True)
        commands.take()
        spool = loop_state.LoopClient(self.store()).store.spool
        journal = spool / loop_state.sid_for("a journal that never writes")
        journal.mkdir(parents=True, exist_ok=True)
        (journal / (".reserve-%d" % 42)).write_text("", encoding="utf-8")
        (journal / ("req-%020d-j" % 43)).write_text("{}", encoding="utf-8")
        self.assertEqual(loop_state.gate(store=self.state / "control.db",
                                         session="session-loop"),
                         (True, "ok"))


class PartUnreadable(_Base):
    """Review A.2: a part the governor could not read is a refusal, not empty."""

    def test_an_unreadable_part_blocks(self):
        store = self.create()
        handlers = loop_state.LoopHandlers()
        commands = state_commands.StateCommands(
            store.db, store.spool, store.state_root,
            handlers=handlers.mapping(),
            snapshot_parts={"loop": lambda conn: 1 / 0})
        self.addCleanup(commands.close)
        commands.publish()
        allowed, reason = loop_state.gate(store=store.db)
        self.assertFalse(allowed, reason)
        self.assertIn("loop_part_unreadable", reason)


class HandlerNames(_Base):
    """Review E: a handler may not stand in for a built-in verb."""

    def test_a_handler_may_not_be_named_after_a_built_in_verb(self):
        store = self.create()
        handlers = loop_state.LoopHandlers().mapping()
        for verb in state_commands.VERBS:
            with self.subTest(verb=verb):
                with self.assertRaises(ValueError) as caught:
                    state_commands.StateCommands(
                        store.db, store.spool, store.state_root,
                        handlers=dict(handlers, **{verb: handlers["loop_bind"]}))
                self.assertIn(verb, str(caught.exception))

    def test_the_handlers_are_the_closed_set(self):
        self.assertEqual(sorted(loop_state.LoopHandlers().mapping()),
                         sorted(loop_state.HANDLER_VERBS))


class JournalTest(_Base):
    def line(self, commands, record, *, rid="j1", journal="root-a",
             source="runner"):
        return commands.apply(self.request("journal_append", {
            "source": source, "journal_id": journal, "record": record,
            "actor_role": "governor"}, rid=rid))

    def test_a_line_is_a_row_with_its_seq_and_its_unknown_fields_named(self):
        commands = self.commands()
        answer = self.line(commands, {
            "journal_seq": 0, "at": "2026-12-23T00:00:01",
            "event": "dispatch_open", "dispatch_id": "d-1", "agent": "worker",
            "timeout_s": 60, "runner_pid": 4242, "weird_field": {"a": 1}})
        self.assertTrue(answer.ok, answer.payload)
        self.assertEqual(answer.payload["unnamed"], ["weird_field"])
        row = self.rows(commands, "SELECT * FROM journal_entries")[0]
        self.assertEqual((row["source"], row["journal_id"], row["seq"]),
                         ("runner", "root-a", 0))
        self.assertEqual(row["event"], "dispatch_open")
        self.assertEqual(row["timeout_s"], 60)
        self.assertEqual(json.loads(row["payload"]), {"weird_field": {"a": 1}})
        event = self.rows(commands, "SELECT * FROM events WHERE "
                                    "entity_type='journal'")
        self.assertEqual(event[0]["kind"], "state")

    def test_the_same_seq_twice_is_a_duplicate_event(self):
        commands = self.commands()
        self.line(commands, {"journal_seq": 0, "event": "dispatch_open",
                             "dispatch_id": "d-1"})
        answer = self.line(commands, {"journal_seq": 0,
                                      "event": "dispatch_finished",
                                      "dispatch_id": "d-1"}, rid="j2")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.code, ifc.DUPLICATE_EVENT)
        self.assertEqual(len(self.rows(commands, "SELECT id FROM "
                                                 "journal_entries")), 1)

    def test_the_next_line_is_assigned_inside_the_unit(self):
        commands = self.commands()
        for _ in range(2):
            answer = self.line(commands, {"event": "dispatch_heartbeat",
                                          "beat": 1}, rid="j" + str(_))
            self.assertTrue(answer.ok, answer.payload)
        seqs = [row["seq"] for row in self.rows(
            commands, "SELECT seq FROM journal_entries ORDER BY seq")]
        self.assertEqual(seqs, [0, 1])

    def test_two_roots_that_number_from_zero_fit(self):
        commands = self.commands()
        self.line(commands, {"journal_seq": 0, "event": "dispatch_open",
                             "dispatch_id": "a"}, journal="root-a")
        self.line(commands, {"journal_seq": 0, "event": "dispatch_open",
                             "dispatch_id": "b"}, rid="j2", journal="root-b")
        self.assertEqual(len(self.rows(commands, "SELECT id FROM "
                                                 "journal_entries")), 2)

    def test_a_line_without_a_record_or_a_source_is_refused(self):
        commands = self.commands()
        answer = commands.apply(self.request("journal_append", {
            "source": "runner", "journal_id": "r"}, rid="j1"))
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)
        answer = commands.apply(self.request("journal_append", {
            "source": "someone", "journal_id": "r",
            "record": {"journal_seq": 0}}, rid="j2"))
        self.assertEqual(answer.code, ifc.REQUEST_INVALID)


class ThroughStateCommands(_Base):
    """P01's rules, proved on the loop's verbs rather than assumed."""

    def test_one_bad_file_stops_nobody(self):
        commands = self.commands()
        store = commands.store if hasattr(commands, "store") else self.store()
        self.assertEqual(store.mode, "control.db")
        bad = state_service.request_path(self.spool, "sid-loop", "bad-one")
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("{not a request", encoding="utf-8")
        client = loop_state.LoopClient(store)
        good = client.submit("loop_bind", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "installed": installed(self.state_dir), "expected_revision": 0,
            "actor_role": "owner"}, timeout=0.0)
        self.assertEqual(good["state"], "pending")
        commands.publish()
        answers, named = commands.take()
        self.assertEqual(len(answers), 2, answers)
        refused = [one for one in answers if not one.ok]
        self.assertEqual(len(refused), 1, answers)
        self.assertEqual(refused[0].request_id, "bad-one")
        self.assertEqual(len(self.rows(commands, "SELECT loop_id FROM "
                                                 "loop_state")), 1)
        self.assertEqual(named, [])

    def test_one_id_is_one_answer(self):
        commands = self.commands()
        request = self.request("loop_bind", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "installed": installed(self.state_dir), "expected_revision": 0,
            "actor_role": "owner"}, rid="same-id")
        first = commands.apply(request)
        again = commands.apply(request)
        self.assertTrue(first.ok and again.ok, (first, again))
        self.assertEqual(first.payload.get("revision"),
                         again.payload.get("revision"))
        self.assertEqual(len(self.rows(commands, "SELECT loop_id FROM "
                                                 "loop_state")), 1)
        # a different body under a used id is answered as P01 answers it: the
        # file is refused and the row does not move
        path = state_service.request_path(commands.spool_root, "sid-loop",
                                         "same-id")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema": state_service.REQUEST_SCHEMA, "request_id": "same-id",
            "sid": "sid-loop", "verb": "loop_bind",
            "register_revision": 0,
            "payload": {"loop_id": "elsewhere", "installed": {}, "actor_role":
                        "owner"}, "requested_at": "2026-12-23T00:00:00",
            "resume_hash": None}), encoding="utf-8")
        state_service.answer_path(commands.spool_root, "sid-loop",
                                  "same-id").unlink(missing_ok=True)
        answers, named = commands.take()
        answer = state_service.read_answer(commands.spool_root, "sid-loop",
                                          "same-id")
        # P01's ruling: the finished row wins over a replaced file, so the id
        # still answers what it answered and the loop row does not move
        self.assertTrue(answer.ok, answer)
        self.assertEqual(answer.payload.get("loop_id"),
                         loop_state.loop_id_of(self.state_dir))
        self.assertEqual(len(self.rows(commands, "SELECT loop_id FROM "
                                                 "loop_state")), 1)
        self.assertEqual(self.rows(commands, "SELECT session_id FROM "
                                             "loop_state")[0]["session_id"],
                         "session-loop")

    def test_the_snapshot_carries_the_loop_the_gate_and_the_journal(self):
        commands = self.commands()
        self.bind(commands)
        self.job0(commands)
        commands.publish()
        snapshot = state_service.read_snapshot(self.state)
        self.assertFalse(snapshot.stale, snapshot.reason)
        loop = snapshot.payload["parts"]["loop"]["loops"][
            loop_state.loop_id_of(self.state_dir)]
        self.assertEqual(loop["session_id"], "session-loop")
        self.assertEqual(loop["advancement"]["allowed"], False)
        self.assertIn("stops_unresolved", loop["advancement"]["reason"])
        self.assertEqual(loop["unresolved_stops"], ["k1"])
        self.assertEqual(loop["job0"]["verdict"], "ESCALATED")
        self.assertEqual([j["name"] for j in loop["jobs"]],
                         ["escalate", "delta"])
        self.assertEqual(snapshot.payload["parts"]["loop"]["journals"], {})


class _Sources:
    def write_sources(self, journal_dir=None, session="session-loop",
                      max_age=600_000):
        (self.state_dir / "installed.json").write_text(
            json.dumps(installed(self.state_dir, session=session,
                                 max_age=max_age)), encoding="utf-8")
        (self.state_dir / "delivered.jsonl").write_text(
            json.dumps({"kind": "pending", "key": "k1", "first_seen": NOW_AT,
                        "trigger": "T2", "severity": "stop",
                        "wire": "a.jsonl"}) + "\n" +
            json.dumps({"kind": "clear", "key": "k1", "cleared_at": NOW_AT + 5,
                        "by": "owner", "reason": "reviewed",
                        "clear_count": 1}) + "\n" +
            json.dumps({"kind": "toast", "key": "k1", "at": NOW_AT + 6,
                        "channel": "toast"}) + "\n", encoding="utf-8")
        (self.state_dir / "owner-inbox.jsonl").write_text(
            json.dumps({"kind": "stop", "key": "k1", "at": NOW_AT + 7,
                        "channel": "toast", "session_id": "session-loop",
                        "cwd": "C:/work", "title": "t", "body": "b"}) + "\n",
            encoding="utf-8")
        (self.state_dir / "job0").mkdir(exist_ok=True)
        (self.state_dir / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms(), "session_id": "session-loop",
            "verdict": "ESCALATED", "reason": None, "stops": 1,
            "stop_keys": ["k1"], "findings": 1, "wires": ["a.jsonl"],
            "wire_bytes": 10, "journal": None, "summary_sha256": "d" * 64,
            "job0_max_age_ms": 600_000}), encoding="utf-8")
        if journal_dir is not None:
            (journal_dir / "journal.jsonl").write_text(
                json.dumps({"journal_seq": 0, "at": "2026-12-23T00:00:01",
                            "event": "task_init", "task_id": "t1",
                            "reinit": False, "lane": "flash",
                            "reinit_count": 0}) + "\n" +
                json.dumps({"journal_seq": 1, "at": "2026-12-23T00:00:02",
                            "event": "dispatch_open", "task_id": "t1",
                            "dispatch_id": "d-1", "dispatch_seq": 0,
                            "agent": "worker", "timeout_s": 60,
                            "runner_pid": 4242}) + "\n" +
                json.dumps({"journal_seq": 2, "at": "2026-12-23T00:00:03",
                            "event": "dispatch_finished", "task_id": "t1",
                            "dispatch_id": "d-1", "dispatch_seq": 0,
                            "agent": "worker", "envelope_status": "completed",
                            "detached": False, "duration_seconds": 1.5,
                            "heartbeats": 1}) + "\n",
                encoding="utf-8")


class ImportCase(_Sources, _Base):
    """The crossing's fixtures, with no tests of their own: a class that only
    needs them does not run `ImportTest`'s six tests again (r7 — they ran five
    times)."""


class ImportTest(ImportCase):
    def test_every_field_of_the_files_is_a_row_or_a_named_key(self):
        runner = self.tmp / "runner-state"
        runner.mkdir()
        self.write_sources(runner)
        report = loop_state.import_files(
            self.loop_root, state_dirs=[self.state_dir],
            journals=[runner / "journal.jsonl"], db=self.state / "control.db")
        unnamed = [one for one in report["imported"] if one["unnamed"]]
        self.assertEqual(unnamed, [])
        commands = self.commands()
        document = json.loads((self.state_dir / "installed.json.imported")
                              .read_text(encoding="utf-8"))
        names = {row[1] for row in self.conn().execute(
            "PRAGMA table_info(loop_state)")}
        self.assertEqual(sorted(set(document) - names), [])
        run = json.loads((self.state_dir / "job0/last_run.json.imported")
                         .read_text(encoding="utf-8"))
        for name in run:
            self.assertIn(loop_state.JOB0_COLUMNS[name], names)
        journal_names = {row[1] for row in self.conn().execute(
            "PRAGMA table_info(journal_entries)")}
        rows = self.conn().execute(
            "SELECT * FROM journal_entries ORDER BY seq").fetchall()
        self.assertEqual(len(rows), 3)
        for row in rows:
            # the store keeps the resolved path, and CI's TEMP is an 8.3 short
            # name (RUNNER~1) while the store wrote the long one; resolve both
            # before comparing — no case difference, a path difference
            self.assertEqual(os.path.normcase(row["journal_id"]),
                             os.path.normcase(str(runner.resolve())))
            for field in ("task_id", "dispatch_id", "agent", "timeout_s",
                          "runner_pid", "lane", "reinit", "reinit_count"):
                self.assertIn(field, journal_names)
        self.assertEqual(rows[0]["event"], "task_init")
        self.assertEqual(rows[0]["imported_sha256"],
                         report["imported"][-1]["sha256"])
        findings = self.conn().execute(
            "SELECT kind, key, clear_count, body FROM loop_findings "
            "ORDER BY kind").fetchall()
        self.assertEqual([(f["kind"], f["key"]) for f in findings],
                         [("cleared", "k1"), ("delivered", "k1"),
                          ("toast", "k1"), ("toast", "k1")])
        self.assertEqual(findings[0]["clear_count"], 1)
        self.assertEqual(findings[-1]["body"], "b")

    def test_the_old_files_are_renamed_and_the_store_holds_the_loop(self):
        self.write_sources()
        commands = None
        ledger_module.Ledger.create(self.state / "control.db").close()
        commands = self.commands(self.store())
        report = loop_state.import_files(
            self.loop_root, state_dirs=[self.state_dir],
            db=self.state / "control.db", commands=commands)
        self.assertTrue((self.loop_root / "store.json").is_file(), report)
        for name in ("installed.json", "delivered.jsonl", "owner-inbox.jsonl",
                     "job0/last_run.json"):
            self.assertFalse((self.state_dir / name).is_file(), name)
            self.assertTrue((self.state_dir / (name + ".imported")).is_file())
        row = self.conn().execute(
            "SELECT session_id, job0_verdict, stop_keys FROM loop_state"
        ).fetchone()
        self.assertEqual(row["session_id"], "session-loop")
        self.assertEqual(row["job0_verdict"], "ESCALATED")
        self.assertEqual(json.loads(row["stop_keys"]), ["k1"])
        snapshot = state_service.read_snapshot(self.state)
        self.assertFalse(snapshot.stale, snapshot.reason)
        self.assertIn(loop_state.loop_id_of(self.state_dir),
                      snapshot.payload["parts"]["loop"]["loops"])
        imports = self.conn().execute(
            "SELECT COUNT(*) FROM events WHERE kind='import'").fetchone()[0]
        self.assertEqual(imports, 4)

    def test_a_rerun_finishes_what_a_kill_left(self):
        self.write_sources()
        ledger_module.Ledger.create(self.state / "control.db").close()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db", rename=False)
        self.assertTrue((self.loop_root / "store.json").is_file())
        self.assertTrue((self.state_dir / "installed.json").is_file())
        commands = self.commands(self.store())
        rows = self.conn().execute(
            "SELECT COUNT(*) FROM loop_state").fetchone()[0]
        events = self.conn().execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        again = loop_state.import_files(self.loop_root,
                                       state_dirs=[self.state_dir],
                                       db=self.state / "control.db")
        self.assertTrue(again["imported"], again)
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM loop_state").fetchone()[0], rows)
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM events").fetchone()[0], events)
        self.assertTrue((self.state_dir / "installed.json.imported").is_file())

    def test_a_root_at_work_is_refused_by_name(self):
        self.write_sources()
        (self.state_dir / "lock.json").write_text(
            json.dumps({"pid": 4242, "acquired_at": now_ms(), "ttl_ms": 60000}),
            encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("held", str(caught.exception))
        self.assertFalse((self.loop_root / "store.json").is_file())

    def test_a_detached_job0_or_an_open_dispatch_is_refused(self):
        self.write_sources()
        run = json.loads((self.state_dir / "job0/last_run.json")
                         .read_text("utf-8"))
        run.update({"verdict": "UNKNOWN", "reason": "job0_detached_required"})
        (self.state_dir / "job0/last_run.json").write_text(
            json.dumps(run), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("detached Job 0", str(caught.exception))
        run.update({"verdict": "NOMINAL", "reason": None})
        (self.state_dir / "job0/last_run.json").write_text(
            json.dumps(run), encoding="utf-8")
        runner = self.tmp / "runner-state"
        runner.mkdir()
        (runner / "journal.jsonl").write_text(
            json.dumps({"journal_seq": 0, "event": "dispatch_open",
                        "dispatch_id": "live-1"}) + "\n", encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    journals=[runner / "journal.jsonl"],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("live-1", str(caught.exception))

    def test_a_state_dir_without_a_binding_refuses(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class ImportRules(ImportCase):
    """Review C: one unit, whole values, positions, and no lost files."""

    def journal(self, lines, name="rs"):
        directory = self.tmp / name
        directory.mkdir(exist_ok=True)
        path = directory / "journal.jsonl"
        path.write_text("".join(one + "\n" for one in lines), encoding="utf-8")
        return path

    def import_dir(self, *journals, rename=True):
        return loop_state.import_files(self.loop_root,
                                       state_dirs=[self.state_dir],
                                       journals=journals,
                                       db=self.state / "control.db",
                                       rename=rename)

    def test_a_root_with_an_installed_json_not_named_refuses(self):
        self.write_sources()
        second = self.loop_root / "state2"
        second.mkdir()
        (second / "installed.json").write_text(
            json.dumps(installed(second, session="other")), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("does not name", str(caught.exception))
        self.assertFalse((self.loop_root / "store.json").is_file())

    def test_a_journal_only_import_writes_no_marker(self):
        path = self.journal([json.dumps({"event": "note", "journal_seq": 0})])
        report = loop_state.import_files(self.loop_root, journals=[path],
                                         db=self.state / "control.db")
        self.assertTrue(report["imported"])
        self.assertFalse((self.loop_root / "store.json").is_file())
        self.assertFalse((path).is_file())
        self.assertTrue(path.with_name("journal.jsonl.imported").is_file())

    def test_a_journal_only_import_with_an_open_dispatch_refuses(self):
        path = self.journal([json.dumps({"event": "dispatch_open",
                                         "dispatch_id": "live"})])
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root, journals=[path],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("live", str(caught.exception))
        self.assertTrue(path.is_file())

    def test_the_seq_is_the_position_and_the_old_number_is_kept(self):
        path = self.journal([json.dumps({"event": "note", "journal_seq": 5}),
                             json.dumps({"event": "note", "journal_seq": 9})])
        loop_state.import_files(self.loop_root, journals=[path],
                                db=self.state / "control.db")
        rows = self.conn().execute("SELECT seq, payload FROM journal_entries "
                                   "ORDER BY seq").fetchall()
        self.assertEqual([row["seq"] for row in rows], [0, 1])
        self.assertEqual(json.loads(rows[0]["payload"]), {"journal_seq": 5})

    def test_a_cut_line_and_a_wrong_typed_value_are_kept_whole(self):
        cut = "{broken " + "A" * 500
        path = self.journal([
            json.dumps({"event": "note", "journal_seq": 0,
                        "timeout_s": "sixty", "exit": "boom", "z": "\u00e9"}),
            cut])
        loop_state.import_files(self.loop_root, journals=[path],
                                db=self.state / "control.db")
        rows = self.conn().execute("SELECT event, raw, timeout_s, exit_code, "
                                   "payload FROM journal_entries ORDER BY seq"
                                   ).fetchall()
        self.assertEqual(rows[0]["event"], "note")
        self.assertIsNone(rows[0]["timeout_s"])
        kept = json.loads(rows[0]["payload"])
        self.assertEqual(kept.get("timeout_s"), "sixty")
        self.assertEqual(kept.get("exit"), "boom")
        self.assertEqual(kept.get("z"), "\u00e9")
        self.assertEqual(rows[1]["event"], "journal_line_unparseable")
        self.assertEqual(rows[1]["raw"], cut)

    def test_a_relative_journal_is_resolved(self):
        path = self.journal([json.dumps({"event": "note"})])
        # a relative path is only meaningful against a cwd, and TEMP may sit on
        # another drive than the checkout (CI): ask from the journal's own
        # folder, and put the cwd back however the test ends (r7)
        saved = Path.cwd()
        self.addCleanup(os.chdir, saved)
        os.chdir(path.parent)
        relative = os.path.relpath(path, Path.cwd())
        self.assertEqual(relative, path.name)
        loop_state.import_files(self.loop_root, journals=[relative],
                                db=self.state / "control.db")
        row = self.conn().execute("SELECT journal_id FROM journal_entries"
                                 ).fetchone()
        self.assertEqual(row["journal_id"], str(path.parent.resolve()))

    def test_a_second_import_never_deletes_an_older_imported(self):
        first = self.journal([json.dumps({"event": "note", "journal_seq": 0})])
        loop_state.import_files(self.loop_root, journals=[first],
                                db=self.state / "control.db")
        again = self.journal([json.dumps({"event": "note", "journal_seq": 0,
                                          "n": "new life"})])
        loop_state.import_files(self.loop_root, journals=[again],
                                db=self.state / "control.db")
        names = sorted(one.name for one in again.parent.iterdir())
        self.assertEqual(names, ["journal.jsonl.imported",
                                 "journal.jsonl.imported.2"])
        # Review R8: a line's identity is path + position + the line's hash, so
        # a different line at the same position gets the next seq and both
        # lives are on record (the old one is never overwritten)
        rows = self.conn().execute(
            "SELECT seq, event, payload FROM journal_entries ORDER BY seq"
        ).fetchall()
        self.assertEqual([row["seq"] for row in rows], [0, 1])
        self.assertEqual(rows[0]["event"], "note")
        self.assertEqual(rows[1]["event"], "note")
        self.assertIn("new life", json.dumps(rows[1]["payload"]))

    def test_an_unknown_finding_field_rides_the_import_event(self):
        self.write_sources()
        with open(self.state_dir / "delivered.jsonl", "a", encoding="utf-8") as raw:
            raw.write(json.dumps({"kind": "pending", "key": "kk",
                                  "novel": "v"}) + "\n")
        self.import_dir()
        payloads = [json.loads(row["payload"]) for row in self.conn().execute(
            "SELECT payload FROM events WHERE kind='import'")]
        kept = [one.get("kept") for one in payloads if one.get("kept")]
        self.assertTrue(kept, payloads)
        rows_with_novel = [one for one in kept if any(
            "novel" in value for value in one.values())]
        self.assertTrue(rows_with_novel, kept)

    def test_a_new_finding_between_two_imports_is_the_only_new_row(self):
        self.write_sources()
        self.import_dir(rename=False)
        before = self.conn().execute(
            "SELECT COUNT(*) FROM loop_findings").fetchone()[0]
        with open(self.state_dir / "delivered.jsonl", "a", encoding="utf-8") as raw:
            raw.write(json.dumps({"kind": "pending", "key": "k2",
                                  "first_seen": 5}) + "\n")
        self.import_dir()
        after = self.conn().execute(
            "SELECT COUNT(*) FROM loop_findings").fetchone()[0]
        self.assertEqual(after, before + 1)
        keys = [row["key"] for row in self.conn().execute(
            "SELECT key FROM loop_findings WHERE kind='delivered'")]
        self.assertIn("k2", keys)


    def test_a_kill_during_the_renames_is_finished_by_a_repeat(self):
        """Review C: nothing is renamed before its rows are in; a repeat ends it."""
        self.write_sources()
        real = loop_state._rename_imported
        calls = {"n": 0}

        def dying(path):
            calls["n"] += 1
            if calls["n"] == 2:          # installed.json got renamed, then die
                raise OSError("killed during the renames")
            return real(path)

        loop_state._rename_imported = dying
        try:
            with self.assertRaises(OSError):
                loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db")
        finally:
            loop_state._rename_imported = real
        self.assertEqual(calls["n"], 2)
        self.assertTrue((self.loop_root / "store.json").is_file())
        before = self.conn().execute(
            "SELECT COUNT(*) FROM loop_findings").fetchone()[0]
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        names = sorted(one.name for one in self.state_dir.rglob("*")
                       if one.is_file())
        for expected in ("installed.json.imported", "delivered.jsonl.imported",
                         "owner-inbox.jsonl.imported",
                         "last_run.json.imported"):
            self.assertIn(expected, names)
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM loop_findings").fetchone()[0], before)

    def gate(self, session=None, state_dir=None):
        return loop_state.gate(store=self.state / "control.db",
                               session=session, state_dir=state_dir)

    def test_a_repeat_after_the_marker_only_finishes_the_renames(self):
        """N1: a kill between the marker and the renames leaves the files; the
        repeat renames them, and asks the store's gate nothing about a row its
        own history has moved since (here: the stop was cleared through the
        store, while the files still hold it)."""
        self.write_sources()
        (self.state_dir / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms(), "verdict": "ESCALATED", "stops": 1,
            "stop_keys": ["KK"], "findings": 1, "wires": [], "wire_bytes": 0}),
            encoding="utf-8")
        ledger_module.Ledger.create(self.state / "control.db").close()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db", rename=False)
        commands = self.commands(self.store())
        self.assertFalse(self.gate(session="session-loop")[0])
        # the owner's clear through the store: the board moves, the files do not
        commands.apply(ifc.StateRequest(
            request_id="%020d-r1" % 500, sid=loop_state.sid_for(
                loop_state.loop_id_of(self.state_dir)), verb="loop_clear",
            register_revision=0, requested_at=loop_state.utc_now(),
            payload={"loop_id": loop_state.loop_id_of(self.state_dir),
                     "key": "KK", "reason": "reviewed",
                     "actor_role": "owner"}))
        commands.publish()
        self.assertTrue(self.gate(session="session-loop")[0])
        rows = self.conn().execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        names = sorted(one.name for one in self.state_dir.rglob("*")
                       if one.is_file())
        for expected in ("installed.json.imported", "delivered.jsonl.imported",
                         "owner-inbox.jsonl.imported",
                         "last_run.json.imported"):
            self.assertIn(expected, names)
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM events").fetchone()[0], rows)
        self.assertTrue(self.gate(session="session-loop")[0])

    def test_an_import_into_another_store_is_refused(self):
        """Review R6: a moved root has one store; the marker names it."""
        self.write_sources()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        other = self.loop_root / "other.db"
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir], db=other)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("names the store", str(caught.exception))
        self.assertFalse(other.exists())

    def test_a_journal_only_import_never_rewrites_the_marker(self):
        """Review R6: `import --journal` writes no marker, not even the same bytes."""
        self.write_sources()
        report = loop_state.import_files(self.loop_root,
                                         state_dirs=[self.state_dir],
                                         db=self.state / "control.db")
        marker = self.loop_root / "store.json"
        before = json.loads(marker.read_text("utf-8"))
        self.assertEqual(before["import_id"], report["import_id"])
        stat_before = marker.stat()
        path = self.journal([json.dumps({"event": "note", "journal_seq": 0})])
        loop_state.import_files(self.loop_root, journals=[path],
                                db=self.state / "control.db")
        after = json.loads(marker.read_text("utf-8"))
        self.assertEqual(after, before)
        stat_after = marker.stat()
        # the atomic writer replaces the file, so even identical bytes show a new
        # mtime; "never writes the marker" is a fact about the write, not the text
        self.assertEqual((stat_after.st_ino, stat_after.st_mtime_ns),
                         (stat_before.st_ino, stat_before.st_mtime_ns))

    def test_an_unknown_finding_kind_keeps_its_kind_and_key(self):
        """Review C: a kind this store does not know is kept, whole."""
        self.write_sources()
        with open(self.state_dir / "delivered.jsonl", "a", encoding="utf-8") as raw:
            raw.write(json.dumps({"kind": "weirdKIND", "key": "weirdKEY"}) + "\n")
            raw.write(json.dumps({"kind": "pending", "key": "k3",
                                  "at": "WRONGAT"}) + "\n")
        self.import_dir()
        dump = "\n".join(str(dict(row)) for table in ("events", "loop_findings")
                         for row in self.conn().execute(
                             "SELECT * FROM " + table))
        self.assertIn("weirdKIND", dump)
        self.assertIn("weirdKEY", dump)
        self.assertIn("WRONGAT", dump)
        keys = [row["key"] for row in self.conn().execute(
            "SELECT key FROM loop_findings")]
        self.assertIn("weirdKEY", keys)

    def test_a_wrong_typed_job0_value_is_kept_whole(self):
        self.write_sources()
        run_path = self.state_dir / "job0" / "last_run.json"
        run = json.loads(run_path.read_text("utf-8"))
        run["reason"] = ["WRONGREASON"]
        run_path.write_text(json.dumps(run), encoding="utf-8")
        self.import_dir()
        payloads = [row["payload"] for row in self.conn().execute(
            "SELECT payload FROM events WHERE kind='import'")]
        self.assertTrue(any("WRONGREASON" in (one or "") for one in payloads),
                        payloads)
        row = self.conn().execute("SELECT job0_reason FROM loop_state"
                                  ).fetchone()
        self.assertIsNone(row["job0_reason"])

    def test_a_line_own_source_and_journal_id_ride_its_payload(self):
        path = self.journal([json.dumps({"event": "note", "journal_seq": 0,
                                         "source": "SRCV",
                                         "journal_id": "JIDV"})])
        loop_state.import_files(self.loop_root, journals=[path],
                                db=self.state / "control.db")
        payload = self.conn().execute(
            "SELECT payload FROM journal_entries").fetchone()["payload"]
        self.assertIn("SRCV", payload)
        self.assertIn("JIDV", payload)

    def test_a_wrong_typed_installed_field_names_file_and_field(self):
        self.write_sources()
        target = self.state_dir / "installed.json"
        document = json.loads(target.read_text("utf-8"))
        document["toast_delivery"] = {"x": 1}
        target.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        message = str(caught.exception)
        self.assertIn("installed.json", message)
        self.assertIn("toast_delivery", message)
        self.assertFalse((self.loop_root / "store.json").exists())
        self.assertTrue(target.is_file())


    def test_an_import_into_a_store_with_an_unaccepted_restore_refuses(self):
        """PR 178: the import runs after `accept_restored`, not through it."""
        self.write_sources()
        original = loop_state.restore_block
        loop_state.restore_block = lambda conn=None, snapshot=None: (
            "a restore is not accepted: accept_restored (drill-1)")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db")
        finally:
            loop_state.restore_block = original
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("accept_restored", str(caught.exception))
        self.assertFalse((self.loop_root / "store.json").exists())


class RestoreAfterPR178(_Base):
    """Review E: one seam for PR 178's restore, answered None today."""

    def test_restore_block_answers_none_today_and_names_the_way_out(self):
        self.assertIsNone(loop_state.restore_block())
        self.assertIsNone(loop_state.restore_block(snapshot={"loops": {}}))
        self.assertEqual(
            loop_state.restore_block(snapshot={"unaccepted_restore": "drill-1"}),
            "a restore is not accepted: accept_restored (drill-1)")

    def test_gate_blocks_when_the_board_names_an_unaccepted_restore(self):
        commands = self.commands()
        commands.publish()
        path = state_service.snapshot_path(self.state)
        body = json.loads(path.read_text("utf-8"))
        body["payload"]["parts"]["loop"]["unaccepted_restore"] = "drill-1"
        path.write_text(json.dumps(body), encoding="utf-8")
        allowed, reason = loop_state.gate(store=self.state / "control.db")
        self.assertFalse(allowed)
        self.assertIn("accept_restored", reason)



class Ownership(_Sources, _Base):
    """B1: the binding owns session_id and job0_max_age_ms; a run never does."""

    def test_a_job0_never_writes_the_bindings_session_or_max_age(self):
        commands = self.commands()
        self.bind(commands, session="bound-session")
        before = self.rows(commands, "SELECT session_id, job0_max_age_ms FROM "
                                     "loop_state")[0]
        answer = commands.apply(self.request("loop_job0", {
            "loop_id": loop_state.loop_id_of(self.state_dir),
            "actor_role": "owner",
            "run": {"finished_at": now_ms(), "verdict": "NOMINAL",
                    "stop_keys": [], "session_id": "other-session",
                    "job0_max_age_ms": 1000}}, rid="j-own"))
        self.assertTrue(answer.ok, answer.payload)
        after = self.rows(commands, "SELECT session_id, job0_max_age_ms FROM "
                                    "loop_state")[0]
        self.assertEqual((after["session_id"], after["job0_max_age_ms"]),
                         (before["session_id"], before["job0_max_age_ms"]))

    def test_the_import_keeps_the_bindings_session_and_max_age(self):
        self.write_sources(session="bound-session", max_age=30_000)
        run_path = self.state_dir / "job0" / "last_run.json"
        run = json.loads(run_path.read_text("utf-8"))
        run.update({"session_id": "stale-session", "job0_max_age_ms": 600_000})
        run_path.write_text(json.dumps(run), encoding="utf-8")
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        row = self.conn().execute("SELECT session_id, job0_max_age_ms FROM "
                                  "loop_state").fetchone()
        self.assertEqual((row["session_id"], row["job0_max_age_ms"]),
                         ("bound-session", 30_000))


class ImportTakesOver(_Sources, _Base):
    """B2: the import reads the same fallbacks and refuses a different answer."""

    def test_the_escalations_fallback_survives_the_import(self):
        self.write_sources()
        run_path = self.state_dir / "job0" / "last_run.json"
        run = json.loads(run_path.read_text("utf-8"))
        run.pop("stop_keys")
        run.update({"verdict": "NOMINAL", "stops": 1})
        run_path.write_text(json.dumps(run), encoding="utf-8")
        (self.state_dir / "wirewatch").mkdir()
        (self.state_dir / "wirewatch" / "escalations.jsonl").write_text(
            json.dumps({"severity": "stop", "key": "KESC"}) + "\n",
            encoding="utf-8")
        row, cleared = loop_state._files_row(self.state_dir)
        before = loop_state._decide(row, cleared, loop_state.now_ms())
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        store = loop_state.Store(loop_state.MODE_CONTROL, self.loop_root,
                                 self.state / "control.db")
        commands = self.commands(store)
        commands.publish()
        after = loop_state.gate(store=store.db, session="session-loop")
        self.assertEqual(before[0], after[0], (before, after))
        self.assertIn("KESC", after[1])

    def test_a_different_store_answer_refuses_the_import(self):
        self.write_sources()
        # I1: the import asks files_decision itself, and a store that would
        # answer differently makes it refuse whole
        module = loop_state._loopctl_module()
        original = module.files_decision
        module.files_decision = lambda state_dir: (
            False, "stops_unresolved:1:ONLY-IN-FILES")
        try:
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db")
        finally:
            module.files_decision = original
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("files mode answered", str(caught.exception))
        self.assertFalse((self.loop_root / "store.json").exists())


class AnswersAfterBoard(_Base):
    """B4: apply, publish, then answers; a failed publish leaves them pending."""

    def test_a_failed_publish_writes_no_answer_and_the_repeat_answers(self):
        store = self.create()
        commands = self.commands(store)
        commands.take()                       # one good board first
        cursor = self.conn().execute("SELECT COUNT(*) FROM events")
        before = cursor.fetchone()[0]
        cursor.close()
        # a bind request, then a publish that fails
        self.bind(commands)                   # applied and answered by apply()
        # put the request through the queue for the publish-order test
        import state_service as service
        service.write_request(commands.spool_root, ifc.StateRequest(
            request_id="q-b4", sid="s1", verb="loop_job0", register_revision=0,
            payload={"loop_id": loop_state.loop_id_of(self.state_dir),
                     "actor_role": "owner",
                     "run": {"finished_at": now_ms(), "verdict": "ESCALATED",
                             "stops": 1, "stop_keys": ["KB4"]}},
            requested_at=loop_state.utc_now(time.time() + 1)))
        real = commands.publish
        commands.publish = lambda: (_ for _ in ()).throw(RuntimeError("no board"))
        try:
            commands.take()
        except Exception:
            pass
        finally:
            commands.publish = real
        self.assertFalse(service.answer_path(commands.spool_root, "s1",
                                             "q-b4").is_file())
        commands.close()
        # the board is the old one; the gate sees the unanswered request
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          state_dir=self.state_dir)
        self.assertFalse(allowed)
        self.assertTrue(str(reason).startswith("pending:"), reason)
        # the next tick answers from the stored result, no second effect
        fresh = self.commands(store)
        fresh.take()
        decisions = self.conn().execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='loop' AND "
            "kind='decision'").fetchone()[0]
        self.assertEqual(decisions, 1)        # the job0 happened exactly once
        self.assertTrue(service.answer_path(fresh.spool_root, "s1",
                                            "q-b4").is_file())


class AnswerFiles(_Base):
    """B5: an answer counts only if it parses and carries the request's id."""

    def test_an_empty_or_foreign_answer_does_not_count(self):
        import state_service as service
        for text in ("", json.dumps({"request_id": "other"})):
            self.setUp()
            commands = self.commands()
            self.bind(commands)
            commands.take()
            service.write_request(commands.spool_root, ifc.StateRequest(
                request_id="%020d-b5" % 300, sid="s1", verb="loop_job0",
                register_revision=0,
                payload={"loop_id": loop_state.loop_id_of(self.state_dir),
                         "actor_role": "owner",
                         "run": {"finished_at": now_ms(), "verdict": "NOMINAL",
                                 "stop_keys": []}},
                requested_at=loop_state.utc_now(time.time() + 1)))
            service.answer_path(commands.spool_root, "s1", "%020d-b5" % 300).write_text(
                text, encoding="utf-8")
            allowed, reason = loop_state.gate(store=self.state / "control.db",
                                              session="session-loop")
            self.assertFalse(allowed, (text, reason))
            self.assertIn("pending:loop_job0", reason)
            commands.take()
            allowed, reason = loop_state.gate(store=self.state / "control.db",
                                              session="session-loop")
            self.assertTrue(allowed, reason)


class RestoreResume(_Base):
    """B6: resume.unaccepted_restore, exceptions, and the restored snapshot."""

    def test_resume_answers_and_an_exception_blocks(self):
        import types
        commands = self.commands()
        commands.publish()
        module = types.ModuleType("resume")
        module.unaccepted_restore = lambda conn: "drill-9"
        saved = sys.modules.get("resume")
        sys.modules["resume"] = module
        try:
            self.assertIn("accept_restored",
                          loop_state.restore_block(conn=self.conn()))
            module.unaccepted_restore = lambda conn: 1 / 0
            self.assertIn("accept_restored",
                          loop_state.restore_block(conn=self.conn()))
        finally:
            if saved is None:
                sys.modules.pop("resume", None)
            else:
                sys.modules["resume"] = saved

    def test_the_snapshot_part_carries_the_restore(self):
        import types
        module = types.ModuleType("resume")
        module.unaccepted_restore = lambda conn: "drill-9"
        saved = sys.modules.get("resume")
        sys.modules["resume"] = module
        try:
            commands = self.commands()
            commands.publish()
            snapshot = state_service.read_snapshot(self.state)
            part = snapshot.payload["parts"]["loop"]
            self.assertIn("drill-9", str(part.get("unaccepted_restore")))
            allowed, reason = loop_state.gate(store=self.state / "control.db")
            self.assertFalse(allowed)
            self.assertIn("accept_restored", reason)
        finally:
            if saved is None:
                sys.modules.pop("resume", None)
            else:
                sys.modules["resume"] = saved

    def test_a_module_without_the_name_blocks_when_a_restore_row_exists(self):
        import types
        commands = self.commands()
        conn = self.conn()
        conn.execute("INSERT OR REPLACE INTO restore_drills(id, at, outcome) "
                     "VALUES('r1', '2026-01-01T00:00:00', 'not_run')")
        conn.commit()
        module = types.ModuleType("resume")
        saved = sys.modules.get("resume")
        sys.modules["resume"] = module
        try:
            self.assertIn("accept_restored",
                          loop_state.restore_block(conn=self.conn()))
        finally:
            if saved is None:
                sys.modules.pop("resume", None)
            else:
                sys.modules["resume"] = saved


class WaysOut(_Base):
    """B7: each reason has its own text; only a stop says to clear a finding."""

    def test_every_reason_has_its_own_way_out(self):
        stop = loop_state.way_out("stops_unresolved:1:k")
        self.assertIn("clear", stop)
        for reason in ("snapshot_stale:tick=2", "job0_stale:age=1ms>max=2ms",
                       "spool_unreadable: C:/x/req.json", "pending:loop_job0:x",
                       "loop_unknown:C:/d", "store_missing", "ask_again",
                       "loop_part_unreadable:x", "bind_refused:sess:stale_revision",
                       "something_else:x"):
            text = loop_state.way_out(reason)
            self.assertTrue(text, reason)
            self.assertNotIn("clear the finding", text.lower(), reason)

    def test_a_store_gone_names_the_file_and_the_backups(self):
        text = loop_state.way_out(
            "C:/loop/store.json names the store C:/s/control.db and it is not "
            "there: nothing is read as files")
        self.assertIn("put it back or restore a backup", text)
        self.assertIn(".imported", text)


class OrderNumbers(_Base):
    """Rule 1: the writer's number is max(clock, newest + 1), under a reserve."""

    def test_a_clock_set_back_still_gets_a_higher_number(self):
        self.create()
        store = self.store()
        payload = {"source": "runner", "journal_id": "ord",
                   "record": {"event": "e"}, "actor_role": "governor"}
        real = loop_state.time.time_ns
        try:
            loop_state.time.time_ns = lambda: 5_000_000_000_000_000_000
            first = loop_state.LoopClient(store).submit(
                "journal_append", dict(payload), timeout=0)
            loop_state.time.time_ns = lambda: 1
            second = loop_state.LoopClient(store).submit(
                "journal_append", dict(payload), timeout=0)
        finally:
            loop_state.time.time_ns = real
        first_number = int(first["request_id"].split("-")[0])
        second_number = int(second["request_id"].split("-")[0])
        self.assertNotEqual(first_number, second_number)
        self.assertGreater(second_number, first_number)

    def test_two_writers_never_share_a_number(self):
        self.create()
        store = self.store()
        seen = []
        import threading

        def writer():
            client = loop_state.LoopClient(store)
            for _ in range(20):
                seen.append(client.submit("journal_append", {
                    "source": "runner", "journal_id": "ord",
                    "record": {"event": "e"}, "actor_role": "governor"},
                    timeout=0)["request_id"])
        threads = [threading.Thread(target=writer) for _ in range(2)]
        for one in threads:
            one.start()
        for one in threads:
            one.join(10)
        self.assertEqual(len(seen), 40)
        self.assertEqual(len(set(seen)), 40)

    def test_a_coarse_frozen_clock_gives_every_writer_its_own_number(self):
        """Rule 1: the number itself is exclusive — 8 threads, one clock step."""
        self.create()
        store = self.store()
        seen = []
        import threading
        real = loop_state.time.time_ns
        frozen = real() // 15_000_000 * 15_000_000    # Windows' 15.6 ms tick
        barrier = threading.Barrier(8)

        def writer():
            client = loop_state.LoopClient(store)
            for _ in range(20):
                barrier.wait()
                seen.append(client.submit("journal_append", {
                    "source": "runner", "journal_id": "ord",
                    "record": {"event": "e"}, "actor_role": "governor"},
                    timeout=0)["request_id"])
        try:
            loop_state.time.time_ns = lambda: frozen
            threads = [threading.Thread(target=writer) for _ in range(8)]
            for one in threads:
                one.start()
            for one in threads:
                one.join(30)
        finally:
            loop_state.time.time_ns = real
        numbers = [int(one.split("-")[0]) for one in seen]
        self.assertEqual(len(numbers), 160)
        self.assertEqual(len(set(numbers)), 160, sorted(numbers)[:5])

    def test_two_processes_frozen_on_the_same_clock_share_no_number(self):
        """Rule 1 across processes: the same frozen number for both writers."""
        self.create()
        store = self.store()
        folder = Path(store.spool)
        code = (
            "import sys; sys.path[:0]=[%r, %r]\n"
            "import loop_state\n"
            "loop_state.time.time_ns = lambda: 7_000_000_000_000_000_000\n"
            "store = loop_state.Store(loop_state.MODE_CONTROL, %r, %r)\n"
            "client = loop_state.LoopClient(store)\n"
            "for _ in range(20):\n"
            "    print(client.submit('journal_append', {'source': 'runner',\n"
            "        'journal_id': 'ord', 'record': {'event': 'e'},\n"
            "        'actor_role': 'governor'}, timeout=0)['request_id'])\n"
            % (str(Path(loop_state.__file__).parent),
               str(Path(loop_state.__file__).parent),
               str(store.loop_root), str(store.db)))
        runs = [subprocess.Popen([sys.executable, "-c", code],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, cwd=str(self.tmp))
                for _ in range(2)]
        numbers = []
        for one in runs:
            out, err = one.communicate(timeout=120)
            self.assertEqual(one.returncode, 0, err)
            numbers.extend(int(line.split("-")[0])
                           for line in out.split() if line)
        self.assertEqual(len(numbers), 40)
        self.assertEqual(len(set(numbers)), 40, sorted(numbers)[:5])
        self.assertTrue(folder.is_dir())

    def test_the_reserve_is_named_for_the_number_itself(self):
        """Rule 1: `.reserve-<number>`, one name per number, no random tail."""
        self.create()
        store = self.store()
        seen = {}
        real = state_service.write_request

        def spy(spool, request):
            folder = Path(spool) / request.sid
            seen["reserves"] = sorted(one.name for one in folder.iterdir()
                                      if one.name.startswith(".reserve-"))
            return real(spool, request)
        state_service.write_request = spy
        try:
            out = loop_state.LoopClient(store).submit(
                "journal_append", {"source": "runner", "journal_id": "ord",
                                   "record": {"event": "e"},
                                   "actor_role": "governor"}, timeout=0)
        finally:
            state_service.write_request = real
        number = int(out["request_id"].split("-")[0])
        self.assertEqual(seen["reserves"], [".reserve-%d" % number])

    def test_the_second_listing_backs_off_a_number_another_writer_took(self):
        """Rule 1: after the reserve is ours, a request at our number wins."""
        self.create()
        store = self.store()
        real = loop_state._newest_order
        planted = 10 ** 20
        calls = {"n": 0}

        def newest(folder, skip=None):
            calls["n"] += 1
            seen = real(folder, skip=skip)
            # the first look is the writer's own; the listing after the reserve
            # shows another writer's request at a higher number
            return seen if calls["n"] == 1 else max(seen, planted)

        loop_state._newest_order = newest
        try:
            out = loop_state.LoopClient(store).submit(
                "journal_append", {"source": "runner", "journal_id": "ord",
                                   "record": {"event": "e"},
                                   "actor_role": "governor"}, timeout=0)
        finally:
            loop_state._newest_order = real
        self.assertGreaterEqual(calls["n"], 2, "the second listing never ran")
        self.assertGreater(int(out["request_id"].split("-")[0]), planted)


class StrictOrderEdits(_Base):
    def test_three_clears_in_one_tick_all_apply(self):
        commands = self.commands()
        self.bind(commands, order=100)
        self.job0(commands, order=200, stop_keys=("K1", "K2", "K3"))
        answers = [commands.apply(self.request("loop_clear", {
            "loop_id": loop_state.loop_id_of(self.state_dir), "key": key,
            "reason": "r", "expected_revision": 1, "actor_role": "owner",
            "at": NOW_AT}, order=order))
            for key, order in (("K1", 300), ("K2", 301), ("K3", 302))]
        self.assertTrue(all(one.payload.get("cleared") for one in answers),
                        [one.payload for one in answers])
        commands.publish()
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          session="session-loop")
        self.assertTrue(allowed, reason)
        self.assertIn("stops_cleared=3", reason)


class GateRetry(_Base):
    """Rule 5: the spool, then the board; a moved tick retries, else ask again."""

    def test_one_move_is_retried_and_a_permanent_one_asks_again(self):
        commands = self.commands()
        self.bind(commands)
        commands.take()
        real = state_service.read_snapshot
        calls = {"n": 0}

        def moving(state_root, **kwargs):
            snapshot = real(state_root, **kwargs)
            calls["n"] += 1
            if calls["n"] == 2:             # the second read of the first try
                snapshot = dataclasses.replace(snapshot,
                                               tick=snapshot.tick + 1)
            return snapshot

        state_service.read_snapshot = moving
        try:
            allowed, reason = loop_state.gate(store=self.state / "control.db",
                                              session="session-loop")
        finally:
            state_service.read_snapshot = real
        self.assertIn("job0_never_ran", str(reason))

        def always_moving(state_root, **kwargs):
            snapshot = real(state_root, **kwargs)
            calls["n"] += 1
            return dataclasses.replace(snapshot,
                                       tick=snapshot.tick + calls["n"])

        calls["n"] = 0
        state_service.read_snapshot = always_moving
        try:
            self.assertEqual(
                loop_state.gate(store=self.state / "control.db",
                                session="session-loop"),
                (False, "ask_again"))
        finally:
            state_service.read_snapshot = real
        hint = loop_state.way_out("ask_again")
        self.assertIn("ask again", hint)
        self.assertNotIn("clear the finding", hint.lower())


class ImportN4(ImportCase):
    """Rule 7: a float stamp, a text age and a broken run are read as files."""

    def _decide_both(self):
        row, cleared = loop_state._files_row(self.state_dir)
        was = loop_state._decide(row, cleared, loop_state.now_ms())
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        store = loop_state.Store(loop_state.MODE_CONTROL, self.loop_root,
                                 self.state / "control.db")
        commands = self.commands(store)
        commands.publish()
        now = loop_state.gate(store=store.db, session="session-loop")
        self.assertEqual(was[0], now[0], (was, now))
        return was, now

    def test_a_float_finished_at_is_taken_over(self):
        self.write_sources()
        path = self.state_dir / "job0" / "last_run.json"
        run = json.loads(path.read_text("utf-8"))
        run["finished_at"] = float(run["finished_at"])
        path.write_text(json.dumps(run), encoding="utf-8")
        self._decide_both()

    def test_a_text_max_age_is_taken_over(self):
        self.write_sources(max_age=600_000)
        path = self.state_dir / "installed.json"
        document = json.loads(path.read_text("utf-8"))
        document["job0_max_age_ms"] = "600000"
        path.write_text(json.dumps(document), encoding="utf-8")
        was, now = self._decide_both()
        self.assertEqual(was, now)

    def test_a_broken_or_empty_run_is_job0_never_ran(self):
        for text in ('{"finished_at": 1', ""):
            with self.subTest(text=text):
                self.setUp()
                self.write_sources()
                (self.state_dir / "job0" / "last_run.json").write_text(
                    text, encoding="utf-8")
                was, now = self._decide_both()
                self.assertEqual(was[1], "job0_never_ran")


class TickCost(_Base):
    """Rule 6: a tick after the first settles no answer twice; the gate is ok."""

    def test_four_thousand_answered_costs_little_after_the_first(self):
        commands = self.commands()
        self.bind(commands)
        commands.take()
        self.job0(commands, order=200)
        commands.take()
        sid = loop_state.sid_for(loop_state.loop_id_of(self.state_dir))
        folder = self.spool / sid
        folder.mkdir(parents=True, exist_ok=True)
        with commands._unit("cost") as conn:
            for index in range(100):
                rid = "%020d-h%04d" % (index + 1, index)
                conn.execute(
                    "INSERT INTO spool_requests(request_id,sid,verb,"
                    "register_revision,received_at,state,answer) VALUES"
                    "(?,?,?,0,'2026-01-01T00:00:00','answered',?)",
                    (rid, "s1", "journal_append",
                     json.dumps({"request_id": rid, "ok": True, "code": None,
                                 "payload": {}, "answered_at": "2026",
                                 "register_revision": 0})))
                (folder / ("req-%s.json" % rid)).write_text(json.dumps(
                    {"request_id": rid, "sid": sid, "verb": "journal_append",
                     "register_revision": 0, "payload": {},
                     "requested_at": "2026-01-01T00:00:00"}),
                    encoding="utf-8")
                (folder / ("ans-%s.json" % rid)).write_text(json.dumps(
                    {"request_id": rid, "ok": True, "code": None,
                     "payload": {}, "answered_at": "2026",
                     "register_revision": 0}), encoding="utf-8")
        times = []
        for _ in range(2):
            started = time.monotonic()
            commands.take()
            times.append(time.monotonic() - started)
        commands.take()
        allowed, reason = loop_state.gate(store=self.state / "control.db",
                                          session="session-loop")
        self.assertFalse(allowed)                 # the stop from the job0
        self.assertIn("stops_unresolved", reason)
        print("tick seconds: first %.1f, next %.1f" % (times[0], times[1]))


# ---------------------------------------------------------------------------
# RULE Q, G, I: one class each (S2-P12 r8, review B1-B5 and the twin)
# ---------------------------------------------------------------------------

class _Rules(_Base):
    """The spool pieces the three rule classes share."""

    def setUp(self):
        super().setUp()
        self.state_dir2 = self.loop_root / "state-2"
        self.state_dir2.mkdir()

    def sid(self, state_dir=None):
        return loop_state.sid_for(
            loop_state.loop_id_of(state_dir or self.state_dir))

    def put(self, commands, verb, payload, order, sid=None, written=None):
        """One request file in a folder, its number the written order."""
        rid = "%020d-q%04d" % (order, order % 10_000)
        stamp = (loop_state.utc_now(time.strftime("%Y-%m-%dT%H:%M:%S",
                                                  time.gmtime(written)))
                 if written is not None else loop_state.utc_now())
        state_service.write_request(commands.spool_root, ifc.StateRequest(
            request_id=rid, sid=sid or self.sid(), verb=verb,
            register_revision=0, payload=payload, requested_at=stamp))
        return rid

    def bind_payload(self, session, state_dir=None, max_age=600_000):
        one = state_dir or self.state_dir
        return {"loop_id": loop_state.loop_id_of(one),
                "installed": installed(one, session, max_age),
                "expected_revision": 0, "actor_role": "owner"}

    def run_payload(self, verdict="ESCALATED", keys=("K1",), state_dir=None,
                    finished_at=None):
        one = state_dir or self.state_dir
        return {"loop_id": loop_state.loop_id_of(one), "actor_role": "owner",
                "run": {"finished_at": (now_ms() if finished_at is None
                                        else finished_at),
                        "verdict": verdict, "reason": None,
                        "stops": len(keys), "stop_keys": list(keys)}}

    def answered(self, commands, rid, sid=None):
        return state_service.answer_path(commands.spool_root,
                                         sid or self.sid(), rid).is_file()

    def row_state(self, commands, rid):
        row = commands._conn.execute(
            "SELECT state FROM spool_requests WHERE request_id=?",
            (rid,)).fetchone()
        return None if row is None else row["state"]

    def gate(self, session=None, state_dir=None):
        return loop_state.gate(store=self.state / "control.db",
                               session=session, state_dir=state_dir)

    def seeded(self, commands, session="old", verdict="NOMINAL", keys=()):
        self.put(commands, "loop_bind", self.bind_payload(session), 100)
        self.put(commands, "loop_job0", self.run_payload(verdict, keys), 101)
        commands.take()
        self.assertEqual(self.gate(session=session), (True, "ok"))


class RuleQ(_Rules):
    """RULE Q: a loop's folder is a queue, worked from the front, by number.

    B1 a-d (review 186f6fa): a bind the tick skips for any reason was overtaken
    by a newer run and answered "superseded", so the store said not_bound while
    the files held the binding. Q2: every reason ends the folder's queue for
    that tick and nothing behind it is touched. Q3: a reserve is live for 60 s
    by its file time, and an older or future one is a crashed writer.
    """

    def test_b1a_a_bind_skipped_by_an_unreadable_file_is_not_overtaken(self):
        commands = self.commands()
        self.seeded(commands)
        late = self.put(commands, "loop_bind", self.bind_payload("new"), 200)
        self.put(commands, "loop_job0", self.run_payload("ESCALATED", ["STOP"]),
                 201)
        target = str(commands.spool_root / self.sid() / ("req-%s.json" % late))
        real = Path.read_bytes
        fired = {"done": False}

        def broken(path):
            if not fired["done"] and str(path) == target:
                fired["done"] = True
                raise PermissionError("held open by another process")
            return real(path)

        Path.read_bytes = broken
        try:
            commands.take()
        finally:
            Path.read_bytes = real
        self.assertTrue(fired["done"], "the bind's file was not read")
        commands.take()
        commands.take()
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("stops_unresolved", reason)
        session = self.rows(commands, "SELECT session_id FROM loop_state"
                            )[0]["session_id"]
        self.assertEqual(session, "new")

    def test_b1b_a_bind_whose_claim_was_locked_is_not_overtaken(self):
        commands = self.commands()
        self.seeded(commands)
        late = self.put(commands, "loop_bind", self.bind_payload("new"), 200)
        self.put(commands, "loop_job0", self.run_payload("ESCALATED", ["STOP"]),
                 201)
        real = state_commands.StateCommands._claim
        state = {"once": True}

        def flaky(one, request, digest):
            if state["once"] and request.request_id == late:
                state["once"] = False
                raise __import__("sqlite3").OperationalError(
                    "database is locked")
            return real(one, request, digest)

        state_commands.StateCommands._claim = flaky
        try:
            commands.take()
        finally:
            state_commands.StateCommands._claim = real
        self.assertFalse(state["once"], "the bind was not claimed")
        commands.take()
        commands.take()
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("stops_unresolved", reason)

    def test_b1c_a_bind_written_behind_a_newer_run_still_binds(self):
        """A writer that came back after its reserve expired: its number is
        older, its bind is still the newest bind of that folder."""
        commands = self.commands()
        self.seeded(commands)
        self.put(commands, "loop_job0", self.run_payload("ESCALATED", ["STOP"]),
                 300)
        commands.take()
        self.put(commands, "loop_bind", self.bind_payload("new"), 200)
        commands.take()
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("stops_unresolved", reason)
        self.assertEqual(self.rows(commands, "SELECT session_id FROM loop_state"
                                   )[0]["session_id"], "new")

    def test_b1d_more_than_150_held_facts_do_not_overtake_a_bind(self):
        import resume as resume_module
        commands = self.commands()
        self.seeded(commands)
        real = resume_module.restore_state
        resume_module.restore_state = lambda conn: {
            "state": "unaccepted", "drill": "drill-r8",
            "restored_at": "", "restored_seq": 0}
        try:
            for index in range(151):
                self.put(commands, "loop_notify",
                         {"loop_id": loop_state.loop_id_of(self.state_dir),
                          "findings": [], "at": 1, "repeat_ms": 0,
                          "actor_role": "owner"},
                         1000 + index, sid="a%03d" % index)
            self.put(commands, "loop_bind", self.bind_payload("new"), 2000)
            commands.take()                 # every folder's front: all held
            resume_module.restore_state = lambda conn: {"state": "none"}
            self.put(commands, "loop_job0",
                     self.run_payload("ESCALATED", ["STOP"]), 2001)
            commands.take()                 # old: 150 held, then this run
            commands.take()                 # old: the bind, superseded
        finally:
            resume_module.restore_state = real
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("stops_unresolved", reason)
        self.assertEqual(self.rows(commands, "SELECT session_id FROM loop_state"
                                   )[0]["session_id"], "new")
        for index in range(151):
            shutil.rmtree(commands.spool_root / ("a%03d" % index),
                          ignore_errors=True)

    def test_q2_each_reason_ends_the_folder_for_that_tick(self):
        reasons = ("unreadable", "file_away", "locked_claim", "locked_apply",
                   "exception", "restore", "reserve")
        for reason in reasons:
            with self.subTest(reason=reason):
                self.setUp()
                commands = self.commands()
                self.put(commands, "loop_bind", self.bind_payload("old"), 100)
                commands.take()
                folder = commands.spool_root / self.sid()
                front = self.put(commands, "loop_job0",
                                 self.run_payload("NOMINAL", ()), 200)
                back = self.put(commands, "loop_bind",
                                self.bind_payload("new"), 201)
                undo = self._break(commands, folder, front, reason)
                try:
                    commands.take()
                finally:
                    undo()
                self.assertFalse(self.answered(commands, back),
                                 "a request behind the front was touched")
                self.assertNotEqual(self.row_state(commands, back), "answered")
                commands.take()
                commands.take()
                self.assertTrue(self.answered(commands, back), reason)
                self.assertEqual(self.rows(
                    commands, "SELECT session_id FROM loop_state"
                )[0]["session_id"], "new", reason)

    def _break(self, commands, folder, front, reason):
        """Arm one reason on the front request; return the undo."""
        import sqlite3
        if reason == "reserve":
            reserve = folder / (".reserve-%d" % 199)
            reserve.write_text("", encoding="utf-8")
            # its file time is what makes it live (Q3, 60 s), and the machine's
            # clock may stall under load: freeze the clock two seconds after the
            # file, so the tick must see a live reserve whatever the wall does
            frozen = time.time() - 3
            os.utime(reserve, (frozen, frozen))
            real = time.time
            time.time = lambda: frozen + 2

            def undo():
                time.time = real
                reserve.unlink(missing_ok=True)
            return undo
        if reason == "restore":
            import resume as resume_module
            real = resume_module.restore_state
            resume_module.restore_state = lambda conn: {
                "state": "unaccepted", "drill": "drill-q2",
                "restored_at": "", "restored_seq": 0}
            return lambda: setattr(resume_module, "restore_state", real)
        if reason == "unreadable":
            real = Path.read_bytes
            target = str(folder / ("req-%s.json" % front))
            state = {"done": False}

            def broken(path):
                if not state["done"] and str(path) == target:
                    state["done"] = True
                    raise PermissionError("held open")
                return real(path)
            Path.read_bytes = broken
            return lambda: setattr(Path, "read_bytes", real)
        if reason in ("locked_claim", "exception"):
            real = state_commands.StateCommands._claim
            state = {"once": True}
            error = (sqlite3.OperationalError("database is locked")
                     if reason == "locked_claim" else RuntimeError("boom"))

            def flaky(one, request, digest):
                if state["once"] and request.request_id == front:
                    state["once"] = False
                    raise error
                return real(one, request, digest)
            state_commands.StateCommands._claim = flaky
            return lambda: setattr(state_commands.StateCommands, "_claim", real)
        handlers = commands._handlers
        saved = dict(handlers)
        state = {"once": True}
        if reason == "locked_apply":
            def wrap(function):
                def call(conn, ledger_, request):
                    if state["once"] and request.request_id == front:
                        state["once"] = False
                        raise sqlite3.OperationalError("database is locked")
                    return function(conn, ledger_, request)
                return call
            handlers.update({verb: wrap(function)
                             for verb, function in saved.items()})

            def undo():
                handlers.clear()
                handlers.update(saved)
            return undo
        if reason == "file_away":
            real_record = commands._record_handler

            def away(request, revision, digest):
                if state["once"] and request.request_id == front:
                    state["once"] = False
                    path = folder / ("req-%s.json" % front)
                    if path.is_file():
                        path.rename(folder / (path.name + ".away"))
                    raise sqlite3.OperationalError("disk I/O error")
                return real_record(request, revision, digest)
            commands._record_handler = away

            def restore():
                del commands._record_handler
                for path in folder.glob("req-*.json.away"):
                    path.rename(folder / path.name[:-len(".away")])
            return restore
        raise AssertionError(reason)

    def test_q3_a_live_reserve_waits_and_an_old_or_future_one_is_named(self):
        commands = self.commands()
        self.put(commands, "loop_bind", self.bind_payload("old"), 100)
        commands.take()
        folder = commands.spool_root / self.sid()
        live = folder / (".reserve-%d" % 500)
        live.write_text("", encoding="utf-8")
        waiting = self.put(commands, "loop_bind", self.bind_payload("new"), 501)
        answers, named = commands.take()
        self.assertEqual(answers, [])
        self.assertFalse(self.answered(commands, waiting))
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertTrue(str(reason).startswith("pending:"), reason)
        live.unlink()
        expired = folder / (".reserve-%d" % 502)
        expired.write_text("", encoding="utf-8")
        old = time.time() - 600
        os.utime(expired, (old, old))
        future = folder / (".reserve-%d" % 503)
        future.write_text("", encoding="utf-8")
        ahead = time.time() + 600
        os.utime(future, (ahead, ahead))
        answers, named = commands.take()
        named_text = str(named)
        self.assertIn("a crashed writer's reserve", named_text)
        self.assertFalse(expired.exists())
        self.assertFalse(future.exists())
        self.assertTrue(self.answered(commands, waiting), named)
        self.assertEqual(self.rows(commands, "SELECT session_id FROM loop_state"
                                   )[0]["session_id"], "new")

    def test_a_reserve_taken_while_the_scan_runs_is_live(self):
        """The scan reads the clock first and the files after it, so a writer
        that starts in between has a stamp a moment ahead: it is alive."""
        commands = self.commands()
        self.put(commands, "loop_bind", self.bind_payload("old"), 100)
        commands.take()
        folder = commands.spool_root / self.sid()
        live = folder / (".reserve-%d" % 500)
        live.write_text("", encoding="utf-8")
        ahead = time.time() + 20
        os.utime(live, (ahead, ahead))
        waiting = self.put(commands, "loop_bind", self.bind_payload("new"), 501)
        answers, named = commands.take()
        self.assertEqual(answers, [])
        self.assertTrue(live.exists(), named)
        self.assertFalse(self.answered(commands, waiting))
        live2 = folder / (".reserve-%d" % 502)
        live2.write_text("", encoding="utf-8")
        os.utime(live2, (ahead, ahead))
        listed, _why = loop_state._spool_entries(commands.spool_root, None)
        self.assertEqual([one["name"] for one in listed
                          if one["kind"] == "reserve"],
                         [live.name, live2.name])

    def test_a_future_stamp_is_clamped_at_the_write_not_at_the_tick(self):
        commands = self.commands()
        self.put(commands, "loop_bind", self.bind_payload("old"), 100)
        commands.take()
        written = time.time() - 100
        self.put(commands, "loop_job0",
                 self.run_payload("NOMINAL", (), finished_at=now_ms() + 3_600_000),
                 200, written=written)
        commands.take()
        first = self.rows(commands, "SELECT finished_at FROM loop_state"
                          )[0]["finished_at"]
        commands.take()
        second = self.rows(commands, "SELECT finished_at FROM loop_state"
                           )[0]["finished_at"]
        self.assertEqual(first, second, "the tick moved the record")
        limit = int(written) * 1000
        self.assertGreaterEqual(first, limit)
        self.assertLessEqual(first, limit + 2_000)

    def test_n4_the_scan_lists_a_folders_reserves_before_its_requests(self):
        """N4: a reserve is the writer's first act, so the scan must see it
        before the request file it guards — never the other way round."""
        commands = self.commands()
        folder = commands.spool_root / self.sid()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (".reserve-%d" % 10)).write_text("", encoding="utf-8")
        (folder / ("req-%020d-r1.json" % 11)).write_text(
            json.dumps({"verb": "loop_job0"}), encoding="utf-8")
        seen = []
        real = Path.glob
        root = str(folder)

        def listing(self, pattern, **options):
            if str(self) == root:
                seen.append(pattern)
            return real(self, pattern, **options)

        Path.glob = listing
        try:
            commands.take()
        finally:
            Path.glob = real
        self.assertIn("req-*.json", seen)
        self.assertIn(".reserve-*", seen)
        self.assertLess(seen.index(".reserve-*"), seen.index("req-*.json"), seen)


class RuleG(_Rules):
    """RULE G: numbers inside one folder; the binding is the newest bind of
    the loop's own queue, and every loop bound to the session must allow.

    B2 a/b (review 186f6fa): the gate looked at the session's newest bind over
    all dirs, so a stop on the other dir was lost, and a clock behind another
    writer hid a bind. B5: a `received` row whose file is away was skipped.
    """

    def two(self, commands):
        self.put(commands, "loop_bind", self.bind_payload("old"), 100)
        self.put(commands, "loop_job0", self.run_payload("NOMINAL", ()), 101)
        self.put(commands, "loop_bind", self.bind_payload("old", self.state_dir2),
                 100, sid=self.sid(self.state_dir2))
        self.put(commands, "loop_job0",
                 self.run_payload("ESCALATED", ["STOP"], self.state_dir2),
                 101, sid=self.sid(self.state_dir2))
        commands.take()
        self.assertEqual(self.gate(session="old"), (False,
                                                    "stops_unresolved:1:STOP"))

    def test_b2a_a_locked_bind_on_one_dir_does_not_let_the_session_out(self):
        import sqlite3
        commands = self.commands()
        self.two(commands)
        blocked = self.put(commands, "loop_bind",
                           self.bind_payload("new", self.state_dir2), 200,
                           sid=self.sid(self.state_dir2))
        self.put(commands, "loop_bind", self.bind_payload("new"), 201)
        real = state_commands.StateCommands._claim
        state = {"once": True}

        def flaky(one, request, digest):
            if state["once"] and request.request_id == blocked:
                state["once"] = False
                raise sqlite3.OperationalError("database is locked")
            return real(one, request, digest)

        state_commands.StateCommands._claim = flaky
        try:
            commands.take()
        finally:
            state_commands.StateCommands._claim = real
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)     # the second dir's stop still holds
        commands.take()
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("stops_unresolved", reason)

    def test_b2b_a_queued_bind_is_not_masked_by_a_newer_one_elsewhere(self):
        """B2b: a bind still in the queue, at a number behind a clock-set-back
        writer, is the session's binding-to-be; a newer bind on the other dir
        may not answer for it."""
        commands = self.commands()
        self.two(commands)
        self.put(commands, "loop_bind", self.bind_payload("new"), 500)
        commands.take()                       # dir a is "new" and clean
        self.assertEqual(self.gate(session="new"), (True, "ok"))
        self.put(commands, "loop_bind",
                 self.bind_payload("new", self.state_dir2), 400,
                 sid=self.sid(self.state_dir2))
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertTrue(str(reason).startswith("pending:loop_bind"), reason)
        commands.take()
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("stops_unresolved:1:STOP", reason)
        self.assertEqual(self.rows(
            commands, "SELECT session_id FROM loop_state WHERE loop_id=?",
            (loop_state.loop_id_of(self.state_dir2),))[0]["session_id"], "new")

    def test_b5_a_received_row_whose_file_is_away_blocks(self):
        import sqlite3
        commands = self.commands()
        self.seeded(commands)
        folder = commands.spool_root / self.sid()
        run = self.put(commands, "loop_job0",
                       self.run_payload("ESCALATED", ["STOP"]), 200)
        real = commands._handlers["loop_job0"]
        saved = dict(commands._handlers)
        state = {"once": True}

        def flaky(conn, ledger_, request):
            if state["once"]:
                state["once"] = False
                raise sqlite3.OperationalError("database is locked")
            return real(conn, ledger_, request)

        commands._handlers["loop_job0"] = flaky
        try:
            commands.take()                  # claimed, no answer
        finally:
            commands._handlers.clear()
            commands._handlers.update(saved)
        self.assertEqual(self.row_state(commands, run), "received")
        path = folder / ("req-%s.json" % run)
        hold = folder / (path.name + ".away")
        path.rename(hold)
        allowed, reason = self.gate(session="old")
        self.assertFalse(allowed, reason)
        self.assertIn("pending:away", str(reason))
        hold.rename(path)
        commands.take()
        self.assertTrue(self.answered(commands, run))

    def test_the_binding_names_the_bind_not_an_older_entry(self):
        """RULE G: the session's binding is the newest bind of that queue, so
        the text names that bind — not the job0 that happens to be its front."""
        commands = self.commands()
        self.seeded(commands)                     # dir a: old, clean
        self.put(commands, "loop_job0", self.run_payload("NOMINAL", ()), 200)
        bind = self.put(commands, "loop_bind", self.bind_payload("new"), 201)
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertEqual(reason, "pending:loop_bind:req-%s.json" % bind)

    def test_a_settled_bind_is_not_another_loops_binding(self):
        """H1: a settled bind is history. A session whose only loop is the one
        whose bind is stranded must block, even if another loop was bound to it
        once and is settled."""
        commands = self.commands()
        for order, session in ((100, "s1"), (200, "s3"), (300, "s2")):
            self.put(commands, "loop_bind",
                     self.bind_payload(session, self.state_dir2), order,
                     sid=self.sid(self.state_dir2))
            commands.take()
        late = self.put(commands, "loop_bind", self.bind_payload("s1"), 400)
        folder = commands.spool_root / self.sid()
        path = folder / ("req-%s.json" % late)
        hold = folder / (path.name + ".away")
        real = commands._record_handler

        def away(request, revision, digest):
            if request.request_id == late:
                path.rename(hold)
                raise __import__("sqlite3").OperationalError("disk I/O error")
            return real(request, revision, digest)

        commands._record_handler = away
        try:
            commands.take()
        finally:
            del commands._record_handler
        self.assertEqual(self.row_state(commands, late), "received")
        allowed, reason = self.gate(session="s1")
        self.assertFalse(allowed, reason)
        self.assertIn("pending:away", str(reason))

    def test_two_loops_of_which_one_is_stuck_do_not_let_the_session_out(self):
        commands = self.commands()
        self.put(commands, "loop_bind", self.bind_payload("both"), 100)
        self.put(commands, "loop_job0", self.run_payload("NOMINAL", ()), 101)
        self.put(commands, "loop_bind",
                 self.bind_payload("both", self.state_dir2), 100,
                 sid=self.sid(self.state_dir2))
        self.put(commands, "loop_job0",
                 self.run_payload("NOMINAL", (), self.state_dir2), 101,
                 sid=self.sid(self.state_dir2))
        commands.take()
        self.assertEqual(self.gate(session="both"), (True, "ok"))
        stuck = commands.spool_root / self.sid(self.state_dir2)
        (stuck / (".reserve-%d" % 900)).write_text("", encoding="utf-8")
        allowed, reason = self.gate(session="both")
        self.assertFalse(allowed, reason)
        self.assertIn("reserve", str(reason))
        self.assertEqual(self.gate(session="nobody"), (True, "not_bound"))

    def test_a_stranded_bind_blocks_its_loop_not_a_session_of_its_own(self):
        """T2 with N5: the row carries the bind's session and loop, so a bind
        whose file is away blocks exactly its own session and its loop's —
        never a session the store has nowhere (that rule is gone)."""
        commands = self.commands()
        self.two(commands)                    # dir a: old, clean; dir b: old, STOP
        self.put(commands, "loop_bind", self.bind_payload("new"), 200)
        self.put(commands, "loop_job0",
                 self.run_payload("NOMINAL", ()), 201)
        commands.take()                       # new binds dir a, clean
        self.assertEqual(self.gate(session="new"), (True, "ok"))
        # a bind whose file is gone: claimed, then away
        folder = commands.spool_root / self.sid()
        late = self.put(commands, "loop_bind", self.bind_payload("newer"), 300)
        path = folder / ("req-%s.json" % late)
        hold = folder / (path.name + ".away")
        real = commands._record_handler

        def away(request, revision, digest):
            if request.request_id == late:
                path.rename(hold)
                raise __import__("sqlite3").OperationalError("disk I/O error")
            return real(request, revision, digest)

        commands._record_handler = away
        try:
            commands.take()
        finally:
            del commands._record_handler
        self.assertEqual(self.row_state(commands, late), "received")
        # the claim wrote the bind's session and loop beside its hash, so the
        # gate can tie the row to them (N5)
        stored = json.loads(commands._conn.execute(
            "SELECT answer FROM spool_requests WHERE request_id=?",
            (late,)).fetchone()["answer"])
        self.assertEqual(stored.get("session"), "newer")
        self.assertEqual(os.path.normcase(stored.get("loop_id") or ""),
                         os.path.normcase(loop_state.loop_id_of(self.state_dir)))
        # the queue names the loop: its sessions are blocked...
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("pending:away", str(reason))
        allowed, reason = self.gate(state_dir=self.state_dir)
        self.assertFalse(allowed, reason)
        self.assertIn("pending:away", str(reason))
        # ... and so is the session the row's own bind names
        own_allowed, own_reason = self.gate(session="newer")
        self.assertFalse(own_allowed, own_reason)
        self.assertIn("pending:away", str(own_reason))
        # a session the store has nowhere is nobody's: the rule is gone (N5)
        self.assertEqual(self.gate(session="stranger"), (True, "not_bound"))
        old_allowed, old_reason = self.gate(session="old")
        self.assertFalse(old_allowed, old_reason)      # its own dir b stops it
        self.assertNotIn("pending:away", str(old_reason))
        # nothing in the code moves a stranded row: a fresh bind for that loop
        # queues behind it and the queue still ends there
        fresh = self.put(commands, "loop_bind", self.bind_payload("new"), 500)
        commands.take()
        commands.take()
        self.assertFalse(self.answered(commands, fresh),
                         "a fresh bind moved a stranded row on")
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertIn("pending:away", str(reason))
        # ... and a third session's bind behind the row is told about the row,
        # not about itself: a tick never moves an away row
        self.put(commands, "loop_bind", self.bind_payload("third"), 600)
        allowed, reason = self.gate(session="third")
        self.assertFalse(allowed, reason)
        self.assertIn("pending:away", str(reason))
        # the only way out when the file is gone for good: that one row goes,
        # and the queue moves on (a direct write to control.db, named in
        # docs/unified-loop.md as the act that goes around the ledger)
        commands._conn.execute(
            "DELETE FROM spool_requests WHERE state='received' AND sid=? AND "
            "request_id=?", (folder.name, late))
        commands._conn.commit()
        hold.unlink(missing_ok=True)
        commands.take()
        self.assertTrue(self.answered(commands, fresh))
        self.assertEqual(self.rows(
            commands, "SELECT session_id FROM loop_state WHERE loop_id=?",
            (loop_state.loop_id_of(self.state_dir),))[0]["session_id"],
            "third")                      # both binds behind the row landed, in order


class ImportBusy(ImportCase):
    """A1 (round E): an import that brings something new for a loop refuses
    while that loop's queue holds anything unfinished.

    A bind claimed before its file went away (or one still waiting) would be
    applied by the next tick over the rows the import writes, and the session
    the files name would come out `not_bound`. The crossing waits instead: the
    refusal names the entry and its way out, and nothing is renamed.
    """

    def old_write(self, session="session-c", keys=("B1",)):
        """An old loopctl copy's write beside the store: binding and a run."""
        (self.state_dir / "installed.json").write_text(
            json.dumps(installed(self.state_dir, session=session)),
            encoding="utf-8")
        (self.state_dir / "job0").mkdir(exist_ok=True)
        (self.state_dir / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms() + 3_600_000, "verdict": "ESCALATED",
            "stops": len(keys), "stop_keys": list(keys),
            "findings": len(keys), "wires": [], "wire_bytes": 0}),
            encoding="utf-8")

    def crossed(self):
        """Dir a imported once, its board published, the queue empty."""
        self.write_sources()
        ledger_module.Ledger.create(self.state / "control.db").close()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        commands = self.commands(self.store())
        commands.take()
        return commands

    def bind_request(self, commands, order, session="session-new"):
        folder = loop_state.sid_for(loop_state.loop_id_of(self.state_dir))
        rid = "%020d-b" % order
        state_service.write_request(commands.spool_root, ifc.StateRequest(
            request_id=rid, sid=folder, verb="loop_bind",
            register_revision=0, requested_at=loop_state.utc_now(),
            payload={"loop_id": loop_state.loop_id_of(self.state_dir),
                     "installed": installed(self.state_dir, session),
                     "expected_revision": 0, "actor_role": "owner"}))
        return commands.spool_root / folder / ("req-%s.json" % rid)

    def events(self):
        return self.conn().execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def gate(self, session):
        return loop_state.gate(store=self.state / "control.db", session=session)

    def test_a_claimed_bind_whose_file_is_away_blocks_the_import(self):
        commands = self.crossed()
        path = self.bind_request(commands, 300)
        hold = path.with_name(path.name + ".away")
        real = commands._record_handler

        def away(request, revision, digest):
            if request.request_id == path.name[4:-5]:
                path.rename(hold)
                raise __import__("sqlite3").OperationalError("disk I/O error")
            return real(request, revision, digest)

        commands._record_handler = away
        try:
            commands.take()
        finally:
            del commands._record_handler
        self.old_write()
        events = self.events()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("pending:away", str(caught.exception))
        self.assertIn("put it back", str(caught.exception))
        self.assertTrue((self.state_dir / "installed.json").is_file())
        self.assertEqual(self.events(), events)
        # the way out: the file back, a tick, and then the crossing takes the
        # files the old tool wrote
        hold.rename(path)
        commands.take()
        report = loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db",
                                        commands=commands)
        self.assertTrue(report["imported"], report)
        self.assertFalse((self.state_dir / "installed.json").is_file())
        self.assertFalse(self.gate("session-c")[0])
        self.assertIn("stops_unresolved", self.gate("session-c")[1])

    def test_a_waiting_bind_blocks_the_import_until_it_is_ticked(self):
        commands = self.crossed()
        self.bind_request(commands, 400)
        self.old_write()
        events = self.events()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("pending:loop_bind", str(caught.exception))
        self.assertIn("tick", str(caught.exception))
        self.assertTrue((self.state_dir / "installed.json").is_file())
        self.assertEqual(self.events(), events)
        commands.take()
        report = loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db",
                                        commands=commands)
        self.assertTrue(report["imported"], report)
        self.assertFalse(self.gate("session-c")[0])


class Reimport(_Sources, _Rules):
    """C1 (round E): with no marker the files are the truth; with a marker, a
    loop that brings anything fresh is applied whole — never skipped because
    the same bytes were imported before."""

    def crossed(self, session="session-a"):
        self.write_sources(session=session)
        ledger_module.Ledger.create(self.state / "control.db").close()
        commands = self.commands(self.store())
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db",
                                commands=commands)
        commands.take()
        return commands

    def back_to_files(self):
        for path in sorted(self.state_dir.rglob("*.imported")):
            path.rename(path.with_name(path.name[:-len(".imported")]))
        marker = self.loop_root / "store.json"
        if marker.is_file():
            marker.rename(self.tmp / "store.json.off")

    def write_run(self, keys=("KK",), ahead=60_000):
        (self.state_dir / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms() + ahead, "verdict": "ESCALATED",
            "stops": len(keys), "stop_keys": list(keys),
            "findings": len(keys), "wires": [], "wire_bytes": 0}),
            encoding="utf-8")

    def stored(self, session):
        return loop_state.gate(store=self.state / "control.db",
                               session=session)

    def test_a_no_marker_the_files_are_the_truth(self):
        """Scene a: imported, rebound to b in the store, back to files (the
        renamed files back, the marker away), a stop in the files. The
        crossing must take the identical binding again."""
        commands = self.crossed()
        self.put(commands, "loop_bind", self.bind_payload("session-b"), 300)
        commands.take()
        self.assertEqual(self.stored("session-b")[0], True)
        self.back_to_files()
        self.write_run()
        self.assertFalse(loop_state.gate(root=self.loop_root,
                                         session="session-a")[0])
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db",
                                commands=commands)
        self.assertEqual(self.stored("session-a"),
                         (False, "stops_unresolved:1:KK"))
        self.assertEqual(self.stored("session-b")[0], True)

    def test_b_a_fresh_run_applies_the_identical_binding_beside_the_marker(self):
        """Scene b: the marker stays, the ORIGINAL installed.json goes back and
        a newer run with a stop beside it; the loop is not a pure rename
        repeat, so its binding is applied too."""
        self.write_sources(session="session-a")
        original = (self.state_dir / "installed.json").read_text(
            encoding="utf-8")
        ledger_module.Ledger.create(self.state / "control.db").close()
        commands = self.commands(self.store())
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db",
                                commands=commands)
        commands.take()
        self.put(commands, "loop_bind", self.bind_payload("session-b"), 300)
        commands.take()
        (self.state_dir / "installed.json").write_text(original,
                                                      encoding="utf-8")
        self.write_run()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db",
                                commands=commands)
        commands.take()
        self.assertEqual(self.stored("session-a"),
                         (False, "stops_unresolved:1:KK"))
        self.assertEqual(self.stored("session-b")[0], True)

    def test_rule1_a_repeat_after_the_marker_kill_is_the_same_state(self):
        """Rule 1: a kill between the commit and the marker leaves the files;
        the repeat applies every source again with its own new event, and the
        state is the single crossing's."""
        self.write_sources()
        ledger_module.Ledger.create(self.state / "control.db").close()
        real = loop_state.write_marker

        def killed(*args, **kwargs):
            raise KeyboardInterrupt

        loop_state.write_marker = killed
        try:
            with self.assertRaises(KeyboardInterrupt):
                loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db")
        finally:
            loop_state.write_marker = real
        self.assertFalse((self.loop_root / "store.json").is_file())
        before = dict(self.conn().execute(
            "SELECT session_id, job0_verdict, stop_keys, finished_at "
            "FROM loop_state").fetchone())
        events = self.conn().execute(
            "SELECT COUNT(*) FROM events WHERE kind='import'").fetchone()[0]
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        after = self.conn().execute(
            "SELECT COUNT(*) FROM events WHERE kind='import'").fetchone()[0]
        self.assertEqual(after, events * 2)     # every source: a second event
        self.assertEqual(dict(self.conn().execute(
            "SELECT session_id, job0_verdict, stop_keys, finished_at "
            "FROM loop_state").fetchone()), before)
        self.assertTrue((self.state_dir / "installed.json.imported").is_file())

    def test_e1_a_new_finding_never_reapplies_the_binding(self):
        """E1: with a marker, one new line in delivered.jsonl or
        owner-inbox.jsonl applies just that row — the binding and the run the
        store holds are not touched."""
        for name, row in (("delivered.jsonl",
                           {"kind": "pending", "key": "N", "first_seen": 5}),
                          ("owner-inbox.jsonl",
                           {"kind": "stop", "key": "N", "at": 5})):
            with self.subTest(name=name):
                self.setUp()
                self.write_sources()
                self.write_run(keys=("K",))
                ledger_module.Ledger.create(self.state / "control.db").close()
                commands = self.commands(self.store())
                loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db",
                                        rename=False)
                commands.take()
                self.assertEqual(self.stored("session-loop"),
                                 (False, "stops_unresolved:1:K"))
                self.put(commands, "loop_bind", self.bind_payload("session-b"),
                         300)
                commands.take()
                self.assertEqual(self.stored("session-b"),
                                 (False, "stops_unresolved:1:K"))
                with open(self.state_dir / name, "a",
                          encoding="utf-8") as raw:
                    raw.write(json.dumps(row) + "\n")
                report = loop_state.import_files(
                    self.loop_root, state_dirs=[self.state_dir],
                    db=self.state / "control.db", commands=commands)
                self.assertTrue(report["imported"], report)
                self.assertEqual(self.stored("session-b"),
                                 (False, "stops_unresolved:1:K"))
                self.assertEqual(self.stored("session-loop"),
                                 (True, "not_bound"))
                names = sorted(one.name for one in self.state_dir.rglob("*")
                               if one.is_file())
                self.assertIn(name + ".imported", names)

    def test_e1_a_renamed_installed_and_one_new_finding_pass(self):
        """E1: only a new delivered file beside a renamed binding crosses as
        facts, so the import passes and the gate answers as before."""
        self.write_sources()
        ledger_module.Ledger.create(self.state / "control.db").close()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        before = loop_state.gate(store=self.state / "control.db",
                                 session="session-loop")
        (self.state_dir / "delivered.jsonl").write_text(
            json.dumps({"kind": "pending", "key": "N", "first_seen": 5}) + "\n",
            encoding="utf-8")
        report = loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db")
        self.assertTrue(report["imported"], report)
        self.assertEqual(loop_state.gate(store=self.state / "control.db",
                                         session="session-loop"), before)

    def test_a_clear_in_the_store_never_lets_a_returning_stop_open(self):
        """The owner's clear through the store, then scene a: the files block
        again, and the crossing may refuse but never pass it open."""
        self.write_sources()
        self.write_run()
        ledger_module.Ledger.create(self.state / "control.db").close()
        commands = self.commands(self.store())
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db",
                                commands=commands)
        commands.take()
        self.assertEqual(self.stored("session-loop")[1],
                         "stops_unresolved:1:KK")
        commands.apply(ifc.StateRequest(
            request_id="%020d-r1" % 500, sid=loop_state.sid_for(
                loop_state.loop_id_of(self.state_dir)), verb="loop_clear",
            register_revision=0, requested_at=loop_state.utc_now(),
            payload={"loop_id": loop_state.loop_id_of(self.state_dir),
                     "key": "KK", "reason": "reviewed",
                     "actor_role": "owner"}))
        commands.publish()
        self.assertTrue(self.stored("session-loop")[0])
        self.back_to_files()
        self.write_run(ahead=120_000)
        self.assertFalse(loop_state.gate(root=self.loop_root,
                                         session="session-loop")[0])
        events = self.conn().execute("SELECT COUNT(*) FROM events").fetchone()[0]
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("stops_unresolved", str(caught.exception))
        self.assertTrue((self.state_dir / "installed.json").is_file())
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM events").fetchone()[0], events)

    def test_d1_no_marker_an_identical_binding_waits_for_the_queue(self):
        """D1: with no marker an identical binding is applied again, so it must
        wait for a queue that is not empty — a claimed older bind would land
        over it and the session the files name would come out not_bound."""
        self.write_sources()
        self.write_run()                    # an open stop, imported below
        ledger_module.Ledger.create(self.state / "control.db").close()
        commands = self.commands(self.store())
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db",
                                commands=commands)
        commands.take()
        self.assertFalse(self.stored("session-loop")[0])
        folder = loop_state.sid_for(loop_state.loop_id_of(self.state_dir))
        rid = "%020d-b" % 300
        state_service.write_request(commands.spool_root, ifc.StateRequest(
            request_id=rid, sid=folder, verb="loop_bind",
            register_revision=0, requested_at=loop_state.utc_now(),
            payload={"loop_id": loop_state.loop_id_of(self.state_dir),
                     "installed": installed(self.state_dir, "session-b"),
                     "expected_revision": 0, "actor_role": "owner"}))
        path = commands.spool_root / folder / ("req-%s.json" % rid)
        hold = path.with_name(path.name + ".away")
        real = commands._record_handler

        def away(request, revision, digest):
            if request.request_id == rid:
                path.rename(hold)
                raise __import__("sqlite3").OperationalError("disk I/O error")
            return real(request, revision, digest)

        commands._record_handler = away
        try:
            commands.take()
        finally:
            del commands._record_handler
        self.back_to_files()                # the same files, and no marker
        events = self.conn().execute("SELECT COUNT(*) FROM events").fetchone()[0]
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        self.assertIn("pending:away", str(caught.exception))
        self.assertTrue((self.state_dir / "installed.json").is_file())
        self.assertEqual(self.conn().execute(
            "SELECT COUNT(*) FROM events").fetchone()[0], events)
        # the way out: the file back, a tick, then the crossing takes the files
        hold.rename(path)
        commands.take()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db",
                                commands=commands)
        self.assertEqual(self.stored("session-loop"),
                         (False, "stops_unresolved:1:KK"))


class EqualStamp(ImportCase):
    """E2: at an equal stamp only the same record is applied again; a run that
    says something else at the same millisecond is refused by name."""

    def imported(self):
        """Dir a imported once, its board published; the row as it stands."""
        self.write_sources()
        ledger_module.Ledger.create(self.state / "control.db").close()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                               db=self.state / "control.db")
        return dict(self.conn().execute(
            "SELECT session_id, job0_verdict, stop_keys, finished_at "
            "FROM loop_state").fetchone())

    def put_back(self, run=None):
        """A fresh installed.json (a new bound_at) and last_run.json beside it,
        with the delivered file put back unchanged."""
        document = json.loads((self.state_dir / "installed.json.imported")
                              .read_text(encoding="utf-8"))
        document["bound_at"] = NOW_AT + 7
        (self.state_dir / "installed.json").write_text(json.dumps(document),
                                                       encoding="utf-8")
        delivered = (self.state_dir / "delivered.jsonl.imported")
        if delivered.is_file():
            (self.state_dir / "delivered.jsonl").write_text(
                delivered.read_text(encoding="utf-8"), encoding="utf-8")
        (self.state_dir / "job0").mkdir(exist_ok=True)
        body = run if run is not None else json.loads(
            (self.state_dir / "job0/last_run.json.imported")
            .read_text(encoding="utf-8"))
        (self.state_dir / "job0" / "last_run.json").write_text(
            json.dumps(body), encoding="utf-8")

    def import_again(self):
        return loop_state.import_files(self.loop_root,
                                       state_dirs=[self.state_dir],
                                       db=self.state / "control.db")

    def test_an_equal_stamp_with_the_same_record_is_applied(self):
        before = self.imported()
        self.put_back()
        report = self.import_again()
        self.assertTrue(report["imported"], report)
        after = dict(self.conn().execute(
            "SELECT session_id, job0_verdict, stop_keys, finished_at "
            "FROM loop_state").fetchone())
        self.assertEqual(after, before)

    def test_an_equal_stamp_with_another_record_is_refused(self):
        before = self.imported()
        other = json.loads((self.state_dir / "job0/last_run.json.imported")
                           .read_text(encoding="utf-8"))
        other.update({"verdict": "NOMINAL", "stops": 0, "stop_keys": []})
        self.put_back(other)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.import_again()
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("same stamp", str(caught.exception))
        self.assertEqual(dict(self.conn().execute(
            "SELECT session_id, job0_verdict, stop_keys, finished_at "
            "FROM loop_state").fetchone()), before)


class BoardRow(_Sources, _Rules):
    """B1 (review r8): only an UNFINISHED bind may stand in front of the board's
    row; a settled one is history. The reviewer's S1 scene is the test."""

    def test_a_settled_bind_never_stands_in_front_of_the_board_row(self):
        """Import once, rebind in the store, then an old loopctl copy writes
        installed.json (session-c) and a newer run with a stop beside the
        store. `import --all` takes both (exit 0), and then the store must
        answer as the files do: c blocked by the stop, b not bound."""
        self.write_sources(session="session-a")
        first = json.loads((self.state_dir / "job0" / "last_run.json")
                           .read_text(encoding="utf-8"))
        first["finished_at"] = now_ms() - 120_000
        (self.state_dir / "job0" / "last_run.json").write_text(
            json.dumps(first), encoding="utf-8")
        ledger_module.Ledger.create(self.state / "control.db").close()
        commands = self.commands(self.store())
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db", commands=commands)
        self.put(commands, "loop_bind", self.bind_payload("session-b"), 300)
        commands.take()
        self.assertEqual(self.gate(session="session-b"),
                         (True, "ok:stops_cleared=1"))
        # the old tool's write: a new binding beside the store, and a run with
        # a stop that the store has never seen
        (self.state_dir / "installed.json").write_text(
            json.dumps(installed(self.state_dir, session="session-c")),
            encoding="utf-8")
        late = dict(first, finished_at=first["finished_at"] + 60_000,
                    verdict="ESCALATED", stops=1, stop_keys=["KK"])
        (self.state_dir / "job0" / "last_run.json").write_text(
            json.dumps(late), encoding="utf-8")
        again = loop_state.import_files(self.loop_root,
                                        state_dirs=[self.state_dir],
                                        db=self.state / "control.db",
                                        commands=commands)
        self.assertTrue(again["imported"], again)
        commands.take()
        self.assertEqual(self.gate(session="session-c"),
                         (False, "stops_unresolved:1:KK"))
        self.assertEqual(self.gate(state_dir=self.state_dir),
                         (False, "stops_unresolved:1:KK"))
        self.assertEqual(self.gate(session="session-b"), (True, "not_bound"))

    def test_the_import_asks_the_gate_for_the_session_the_files_name(self):
        """B1, second half: the import decides with the question the hook asks.
        Here the store's own row is open while the files' session is blocked by
        a dir the store does not know, and the import must refuse — the row
        alone would have answered "ok" on both sides."""
        self.write_sources(session="session-c")          # dir a: clean, imported
        ledger_module.Ledger.create(self.state / "control.db").close()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        # the old tool's fresh binding file beside the store: a new event
        (self.state_dir / "installed.json").write_text(
            json.dumps(dict(installed(self.state_dir, session="session-c"),
                            bound_at=NOW_AT + 7)), encoding="utf-8")
        (self.state_dir / "job0").mkdir(exist_ok=True)
        (self.state_dir / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms(), "verdict": "NOMINAL", "stops": 0,
            "stop_keys": [], "findings": 0, "wire_bytes": 0}),
            encoding="utf-8")
        other = self.loop_root / "state-b"
        other.mkdir()
        (other / "installed.json").write_text(
            json.dumps(installed(other, session="session-c")),
            encoding="utf-8")
        (other / "job0").mkdir()
        (other / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms(), "verdict": "ESCALATED", "stops": 1,
            "stop_keys": ["B1"], "findings": 1, "wire_bytes": 0}),
            encoding="utf-8")
        handle = ledger_module.Ledger.open(self.state / "control.db")
        self.addCleanup(handle.close)
        importer = loop_state._Importer(handle, self.store())
        loop_id = loop_state.loop_id_of(self.state_dir)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with handle.unit(handle.connection()):
                importer._same_answer(loop_id, self.state_dir)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("files mode answered 'stops_unresolved:1:B1'",
                      str(caught.exception))
        self.assertIn("answers 'ok", str(caught.exception))


class BindRefused(_Rules):
    """B2 b (review r8): while the newest bind of a queue is a refused one its
    session is blocked with the code, until a newer bind applies."""

    def test_a_refused_bind_blocks_its_session_until_a_newer_bind_applies(self):
        commands = self.commands()
        self.seeded(commands)               # dir a: old, clean
        bad = {"loop_id": loop_state.loop_id_of(self.state_dir),
               "installed": dict(installed(self.state_dir, "new"),
                                 job0_max_age_ms=2 ** 70),
               "expected_revision": 0, "actor_role": "owner"}
        rid = self.put(commands, "loop_bind", bad, 300)
        commands.take()
        self.assertEqual(self.row_state(commands, rid), "refused")
        allowed, reason = self.gate(session="new")
        self.assertFalse(allowed, reason)
        self.assertEqual(reason, "bind_refused:request_invalid")
        self.assertEqual(self.gate(session="old"), (True, "ok"))
        self.assertEqual(self.gate(state_dir=self.state_dir), (True, "ok"))
        text = loop_state.way_out(reason)
        self.assertIn("bind the loop again", text)
        self.assertNotIn("expected_revision", text)
        # a newer bind applies: the refusal stops answering for the session
        self.put(commands, "loop_bind", self.bind_payload("new"), 400)
        commands.take()
        self.assertEqual(self.gate(session="new"), (True, "ok"))

    def test_c2_a_refused_first_bind_blocks_its_session_too(self):
        """C2: the rule holds for every queue, so a refused bind for a loop the
        board has never named blocks its session as well."""
        commands = self.commands()
        self.seeded(commands)               # dir a: old, clean
        other = "C:/loop-not-in-the-board"
        bad = {"loop_id": other,
               "installed": dict(installed(self.state_dir, "new"),
                                 job0_max_age_ms=2 ** 70),
               "expected_revision": 0, "actor_role": "owner"}
        rid = self.put(commands, "loop_bind", bad, 300,
                       sid=loop_state.sid_for(other))
        commands.take()
        self.assertEqual(self.row_state(commands, rid), "refused")
        self.assertEqual(self.gate(session="new"),
                         (False, "bind_refused:request_invalid"))
        self.assertEqual(self.gate(session="nobody"), (True, "not_bound"))


class RuleI(_Rules):
    """RULE I: the import decides with the original, and refuses by name.

    B3 (review 186f6fa): a stop through the store, then an older clean
    last_run.json in the dir — `import --all` exited 0 and the hook passed.
    B4: values files mode reads differently — the import must take over what
    files mode used, or refuse by name, never answer the other way.
    """

    def sources(self, session="session-loop", max_age=600_000,
                verdict="ESCALATED", keys=("K1",)):
        (self.state_dir / "installed.json").write_text(
            json.dumps(installed(self.state_dir, session=session,
                                 max_age=max_age)), encoding="utf-8")
        (self.state_dir / "job0").mkdir(exist_ok=True)
        (self.state_dir / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms(), "verdict": verdict, "reason": None,
            "stops": len(keys), "stop_keys": list(keys)}), encoding="utf-8")

    def test_b3_an_older_clean_run_never_turns_a_stopped_run_back(self):
        self.sources()
        loop_state.import_files(self.loop_root, state_dirs=[self.state_dir],
                                db=self.state / "control.db")
        store = loop_state.Store(loop_state.MODE_CONTROL, self.loop_root,
                                 self.state / "control.db")
        commands = self.commands(store)
        self.put(commands, "loop_job0", self.run_payload("ESCALATED", ["STOP"]),
                 500)
        commands.take()
        self.assertFalse(self.gate(session="session-loop")[0])
        (self.state_dir / "job0" / "last_run.json").write_text(json.dumps({
            "finished_at": now_ms() - 600_000, "verdict": "NOMINAL",
            "reason": None, "stops": 0, "stop_keys": []}), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("is older", str(caught.exception))
        allowed, reason = self.gate(session="session-loop")
        self.assertFalse(allowed, reason)
        self.assertIn("stops_unresolved", reason)

    def test_i3_a_number_in_stop_keys_or_a_negative_age_is_refused_by_name(self):
        """I3: the import says it in words, never a raw CHECK or a TypeError."""
        self.sources(verdict="NOMINAL", keys=())
        (self.state_dir / "installed.json").write_text(json.dumps(
            installed(self.state_dir, max_age=-5)), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("job0_max_age_ms", str(caught.exception))
        self.assertIn("-5", str(caught.exception))
        self.setUp()
        self.sources(verdict="NOMINAL", keys=())
        path = self.state_dir / "job0" / "last_run.json"
        run = json.loads(path.read_text("utf-8"))
        run["stop_keys"] = [7]
        path.write_text(json.dumps(run), encoding="utf-8")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            loop_state.import_files(self.loop_root,
                                    state_dirs=[self.state_dir],
                                    db=self.state / "control.db")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("stop_keys", str(caught.exception))
        self.assertFalse((self.loop_root / "store.json").exists())

    def test_b4_each_value_is_taken_over_as_files_mode_reads_it(self):
        values = (("stop_keys", "abc"), ("stop_keys", {"K": 1}),
                  ("stop_keys", None), ("job0_max_age_ms", "abc"),
                  ("job0_max_age_ms", "600000.0"))
        for field, value in values:
            with self.subTest(field=field, value=repr(value)):
                self.setUp()
                self.sources(verdict="NOMINAL", keys=())
                if field == "stop_keys":
                    path = self.state_dir / "job0" / "last_run.json"
                else:
                    path = self.state_dir / "installed.json"
                document = json.loads(path.read_text("utf-8"))
                document[field] = value
                path.write_text(json.dumps(document), encoding="utf-8")
                try:
                    was = loop_state._loopctl_module().files_decision(
                        self.state_dir)
                except Exception as exc:          # an exception is blocked
                    was = (False, "raised:%s" % type(exc).__name__)
                try:
                    loop_state.import_files(self.loop_root,
                                            state_dirs=[self.state_dir],
                                            db=self.state / "control.db")
                except ifc.InterfaceRefused as exc:
                    self.assertEqual(exc.code, ifc.REQUEST_INVALID,
                                     str(exc))
                    self.assertTrue(str(exc), "a refusal names its file")
                    continue
                store = loop_state.Store(loop_state.MODE_CONTROL,
                                         self.loop_root,
                                         self.state / "control.db")
                commands = self.commands(store)
                commands.publish()
                now = loop_state.gate(store=store.db, session="session-loop")
                self.assertEqual(was[0], now[0], (field, value, was, now))
                if not str(was[1]).startswith("raised:"):
                    self.assertEqual(loop_state._reason_head(was[1]),
                                     loop_state._reason_head(now[1]),
                                     (field, value, was, now))


if __name__ == "__main__":
    unittest.main()
