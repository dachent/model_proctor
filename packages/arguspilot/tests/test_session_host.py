#!/usr/bin/env python3
"""P3 (S7a-A): the SessionHost adapter against a real loopback fake host.

The fake is an HTTP server serving the table made from the host's own API
description, and the shipped `HTTPTransport` talks to it: the same code a
governor runs, over a socket, with a real bearer check. Invented ids and tokens
only; no test reads the real instance directory or calls a real host.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "gov"))

import fake_host  # noqa: E402
import host_api_table  # noqa: E402
import host_instances  # noqa: E402
import interfaces as ifc  # noqa: E402
import session_host  # noqa: E402
import state_schema as schema  # noqa: E402
from lease_store import LeaseStore  # noqa: E402

TOKEN = "testbearer-zzzzzzzzzzzzzzzz"
PY = sys.executable


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s7a-sh-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "control.db"
        self.conn = schema.open_control(self.db, create=True)
        self.addCleanup(self.conn.close)
        self.leases = LeaseStore(self.db)
        self.addCleanup(self.leases.close)
        self.root = self.tmp / "instances"
        self.root.mkdir()
        self.token_path = self.tmp / "server.token"
        self.fake = fake_host.FakeHost(token=TOKEN).start()
        self.addCleanup(self.fake.stop)
        self.publish(self.fake)
        self.pages = []
        self.waits = []
        self.instances = host_instances.HostInstances(
            self.root, self.token_path, retry=lambda: None)
        self.host = session_host.SessionHost(
            self.instances, session_host.HTTPTransport(limit=5.0),
            conn=self.conn, slots=session_host.SlotGate(self.leases),
            pages=lambda kind, payload: self.pages.append((kind, payload)),
            wait=self.waits.append)

    def tearDown(self):
        self.assertEqual(getattr(self.fake, "invalid_answers", []), [],
                         "the fake answered outside the host's own schemas")

    # -- helpers ----------------------------------------------------------
    def publish(self, fake, name="host.json", **over):
        """Publish an instance record for the fake, as the host would."""
        self.token_path.write_text(fake.token + "\n", encoding="utf-8")
        record = {"server_id": fake.server_id, "host_version": fake.host_version,
                  "product": "kimi-code-desktop", "host": "127.0.0.1",
                  "port": fake.port, "pid": os.getpid(),
                  "started_at": int(time.time() * 1000),
                  "heartbeat_at": int(time.time() * 1000)}
        record.update(over)
        (self.root / name).write_text(json.dumps(record), encoding="utf-8")

    def lease(self, scope="s1/lane", owner="gov", ttl=600):
        return self.leases.acquire("session", scope, owner, (), ttl)

    def bind(self, lane="s1/lane", scope="s1/lane", **kw):
        held = kw.pop("lease", None) or self.lease(scope)
        return self.host.bind(lane, held.lease_id, scope, **kw)

    def row(self, sid):
        found = self.conn.execute("SELECT * FROM sessions WHERE sid=?",
                                  (sid,)).fetchone()
        return None if found is None else dict(found)

    def calls(self, name):
        return [one for one in self.fake.requests if one["route"] == name]

    def intents(self, lease_id):
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='session_intent' "
            "AND entity_id=? ORDER BY seq", ("lease:" + lease_id,)).fetchall()
        return [json.loads(one["payload"])["phase"] for one in rows]


class Contract(Base):
    def test_the_table_is_the_one_the_host_serves(self):
        self.assertEqual(session_host.API_VERSION,
                         host_api_table.load()["api"]["version"])
        for name, row in session_host.CALLS.items():
            self.assertTrue(row["path"].startswith("/api/v1/"), name)
            self.assertEqual(row["answer"]["envelope"],
                             ["code", "msg", "data", "request_id"], name)

    def test_every_call_the_adapter_makes_is_a_table_row(self):
        bound = self.bind()
        sid = bound.session_id
        self.host.meta()
        self.host.session(sid)
        self.host.rename(sid, ">> s1/lane")
        self.host.prompt(sid, "go", "p-1")
        self.host.prompts(sid)
        self.host.turns(sid)
        self.host.abort(sid, "p-9")
        self.host.cancel(sid)
        self.host.list_sessions()
        used = {one["route"] for one in self.fake.requests}
        self.assertLessEqual(used, set(session_host.CALLS))
        self.assertIn("prompt", used)
        self.assertIn("cancel", used)

    def test_a_refused_code_is_a_refusal_that_names_it(self):
        bound = self.bind()
        self.fake.error = (40001, "unsupported action: nope")
        sent = self.host.prompt(bound.session_id, "go", "p-2")
        self.assertEqual(sent.state, "not_done")
        self.assertEqual(sent.code, ifc.REQUEST_INVALID)
        self.assertEqual(sent.host_code, 40001)
        self.assertIn("40001", sent.detail)
        self.fake.error = (40101, "Unauthorized")
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.session(bound.session_id)
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)

    def test_the_deadline_is_one_limit_for_the_whole_call(self):
        self.fake.drip = (6, 16, True)    # a body dripped for six seconds
        started = time.monotonic()
        answer = session_host.HTTPTransport(limit=1.0)(
            self.host._instance(), "GET", "/api/v1/sessions", None,
            {"Authorization": "Bearer " + TOKEN})
        took = time.monotonic() - started
        self.assertEqual(answer.status, 0, "a dripping body held the call")
        self.assertGreaterEqual(took, 0.8,
                                "the connection dropped before the deadline: "
                                "%.2fs" % took)
        self.assertLess(took, 4.0)


class Titles(Base):
    def test_the_title_is_made_in_one_place(self):
        self.assertEqual(session_host.title_for("s1/lane"), ">> s1/lane")
        self.assertEqual(session_host.title_for("s1/lane", ">> s1/lane"),
                         ">> >> s1/lane")
        with self.assertRaises(session_host.SessionHostRefused):
            session_host.title_for("  ")

    def test_a_child_names_its_parent_by_id_and_title(self):
        parent = self.bind(lane="s1/lane", scope="s1/lane")
        held = self.lease("s1/lane/child")
        child = self.host.bind("s1/lane", held.lease_id, "s1/lane/child",
                               parent_sid=parent.session_id,
                               parent_title=">> s1/lane")
        self.assertEqual(child.state, "done")
        self.assertEqual(child.title, ">> >> s1/lane")
        self.assertEqual(self.row(child.session_id)["parent_sid"],
                         parent.session_id)


class Bind(Base):
    def test_every_start_records_instance_session_and_name(self):
        bound = self.bind(lane="s1/lane")
        self.assertEqual(bound.state, "done")
        row = self.row(bound.session_id)
        for field in ("sid", "name", "lane", "host_instance_id",
                      "host_session_id", "lease_id", "imported_at", "read_back",
                      "state"):
            self.assertTrue(row[field], f"{field} is empty in the row")
        self.assertEqual(row["lane"], "s1/lane",
                         "the lane is not the full name")
        self.assertEqual(row["host_instance_id"], "srv-a")
        self.assertEqual(row["read_back"], ">> s1/lane")
        self.assertEqual(row["state"], "active")
        self.assertEqual([one["route"] for one in self.fake.requests][:2],
                         ["list", "list"], "the lease was not looked up first")
        self.assertEqual(self.intents(bound.lease_id),
                         ["creating", "created"],
                         "the intent was not written before the call")

    def test_a_create_states_the_model(self):
        bound = self.host.bind("s1/lane", self.lease().lease_id, "s1/lane",
                               model="fireworks/deepseek-v4p1-flash-1017")
        self.assertEqual(bound.state, "done")
        created = [one for one in self.fake.requests if one["route"] == "create"]
        self.assertTrue(created)
        self.assertIn("agent_config", created[0]["keys"])

    def test_a_host_that_is_down_before_the_start_holds_no_slot(self):
        self.fake.stop()
        dead = subprocess.Popen([PY, "-c", "pass"])
        dead.wait(timeout=30)
        self.publish(self.fake, pid=dead.pid)
        self.assertFalse(self.instances.alive(self.instances.read()
                                              if False else
                                              host_instances.Instance(
                                                  server_id="srv-a",
                                                  host="127.0.0.1", port=1,
                                                  pid=dead.pid)))
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.bind(lane="s1/lane")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                         "a dead host pid was read as alive")
        self.assertEqual(self.leases.held_slots("s1/lane"), [],
                         "a host that never got the create kept the slot")
        self.assertEqual(self.fake.creates, 0)
        self.assertIn("host_unreachable", [kind for kind, _ in self.pages])

    def test_a_refused_create_frees_the_slot_and_is_not_done(self):
        self.fake.error_on = "create"
        self.fake.error = (40001, "unsupported action: sessions")
        bound = self.bind(lane="s1/lane")
        self.assertEqual(bound.state, "not_done")
        self.assertEqual(bound.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.leases.held_slots("s1/lane"), [])
        self.assertEqual(self.intents(bound.lease_id)[-1], "not_created")

    def test_a_lost_create_reply_is_adopted_from_the_look_up(self):
        """review 2 B6: the session that landed is adopted, slot and all."""
        self.fake.lose_on = ("create", "after")
        self.fake.delay_listings = 0
        bound = self.bind(lane="s1/lane")
        self.assertEqual(bound.state, "done", bound.detail)
        self.assertTrue(bound.reconciled)
        self.assertIsNotNone(bound.slot_id,
                             "the adopted session has no slot")
        self.assertEqual(self.fake.creates, 1)

    def test_a_create_that_never_lands_is_unknown_and_holds_its_slot(self):
        self.fake.lose_on = ("create", "after")
        self.fake.delay_listings = 9
        bound = self.bind(lane="s1/lane")
        self.assertEqual(bound.state, "unknown")
        self.assertTrue(bound.holds_slot)
        self.assertEqual([one.slot_id for one in self.leases.held_slots("s1/lane")],
                         [bound.slot_id])

    def test_a_second_bind_on_one_lease_adopts_and_creates_nothing(self):
        self.fake.lose_on = ("create", "after")
        self.fake.delay_listings = 0
        held = self.lease("s1/lane")
        first = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        self.assertEqual(first.state, "done")
        creates = self.fake.creates
        self.fake.lose_on = None
        again = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        self.assertEqual(again.state, "done")
        self.assertEqual(self.fake.creates, creates,
                         "a second session was created on one lease")

    def test_two_sessions_on_one_lease_are_refused_not_adopted(self):
        held = self.lease("s1/lane")
        self.fake.add("session_x1", ">> s1/lane", {"lease_id": held.lease_id})
        self.fake.add("session_x2", ">> s1/lane", {"lease_id": held.lease_id})
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.reconcile(held.lease_id, lane="s1/lane", wait=False)
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)


class Guard(Base):
    def test_a_wrong_bearer_sends_nothing_and_leaks_nothing(self):
        bound = self.bind()
        before = len(self.fake.requests)
        sent = self.host.prompt(bound.session_id, "go", "p-1",
                                bearer="other-token")
        self.assertEqual(sent.state, "not_done")
        self.assertEqual(sent.code, ifc.CHECK_REFUSED)
        self.assertEqual(len(self.fake.requests), before)
        for text in (sent.detail or "", repr(self.instances.read()),
                     self.fake.written(), repr(self.row(bound.session_id))):
            self.assertNotIn(TOKEN, text or "")
            self.assertNotIn("other-token", text or "")

    def test_a_token_of_the_wrong_shape_is_refused_typed(self):
        bound = self.bind()
        self.token_path.write_text(TOKEN + " tail", encoding="utf-8")
        before = len(self.fake.requests)
        sent = self.host.prompt(bound.session_id, "go", "p-1")
        self.assertEqual(len(self.fake.requests), before,
                         "a token of the wrong shape was sent anyway")
        self.assertEqual(sent.state, "not_done")
        self.assertEqual(sent.code, ifc.CHECK_REFUSED)
        self.assertNotIn(TOKEN, sent.detail or "")
        self.token_path.write_text(TOKEN + "\n", encoding="utf-8")

    def test_a_session_bound_to_another_instance_is_refused(self):
        bound = self.bind()
        self.conn.execute("UPDATE sessions SET host_instance_id='srv-old' "
                          "WHERE sid=?", (bound.session_id,))
        self.conn.commit()
        before = len(self.fake.requests)
        sent = self.host.prompt(bound.session_id, "go", "p-1")
        self.assertEqual(sent.state, "done",
                         "the host has the session, so the row follows it")
        self.assertEqual(self.row(bound.session_id)["host_instance_id"],
                         "srv-a", "the row kept the old instance")
        self.fake.delete(bound.session_id)
        self.conn.execute("UPDATE sessions SET host_instance_id='srv-old' "
                          "WHERE sid=?", (bound.session_id,))
        self.conn.commit()
        refused = self.host.prompt(bound.session_id, "go", "p-2")
        self.assertEqual(refused.state, "not_done")
        self.assertEqual(refused.code, ifc.CHECK_REFUSED)

    def test_an_abort_outside_the_table_is_refused(self):
        bound = self.bind()
        with self.assertRaises(session_host.SessionHostRefused):
            self.host._call("cancel", self.host._instance(), body={"nope": 1},
                            sid=bound.session_id)


class Prompts(Base):
    def test_a_prompt_takes_its_id_and_a_steer_is_a_prompt_with_delivery(self):
        bound = self.bind()
        sid = bound.session_id
        sent = self.host.prompt(sid, "go", "p-1")
        self.assertEqual(sent.state, "done")
        self.assertEqual(self.fake.sessions[sid]["active"]["prompt_id"], "p-1")
        steered = self.host.steer(sid, "hurry", "p-2")
        self.assertEqual(steered.state, "done")
        prompts = [one for one in self.fake.requests if one["route"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[-1]["keys"], ["content", "delivery"])

    def test_the_queue_abort_then_cancel_is_the_stop_order(self):
        bound = self.bind()
        sid = bound.session_id
        self.host.prompt(sid, "first", "p-1")
        self.host.prompt(sid, "second", "p-2")
        self.assertEqual(self.host.prompts(sid).queued, ("p-2",))
        aborted = self.host.abort(sid, "p-2")
        self.assertEqual(aborted.state, "done")
        self.assertEqual(self.host.prompts(sid).queued, ())
        cancelled = self.host.cancel(sid)
        self.assertEqual(cancelled.state, "done")
        self.assertEqual(self.host.session(sid).activity, "idle")
        self.assertEqual([one["outcome"] for one in self.host.turns(sid)],
                         ["interrupted"])

    def test_a_running_abort_answers_done_and_interrupts_the_turn(self):
        """2.11.0: aborting the prompt that is running stops its turn (S-LOCK)."""
        bound = self.bind()
        sid = bound.session_id
        self.host.prompt(sid, "first", "p-1")
        self.assertEqual(self.host.session(sid).activity, "turn")
        aborted = self.host.abort(sid, "p-1")
        self.assertEqual(aborted.state, "done", aborted.detail)
        self.assertEqual(self.host.session(sid).activity, "idle")
        self.assertEqual([one["outcome"] for one in self.host.turns(sid)],
                         ["interrupted"])

    def test_a_cancel_alone_leaves_the_queue_running(self):
        bound = self.bind()
        sid = bound.session_id
        self.host.prompt(sid, "first", "p-1")
        self.host.prompt(sid, "second", "p-2")
        self.host.cancel(sid)
        self.assertEqual(self.host.session(sid).activity, "turn",
                         "the host started the queued prompt: the stop's first "
                         "act is the abort (S3 finding 1)")

    def test_a_swallowed_prompt_is_not_resent_inside_the_window(self):
        bound = self.bind()
        sid = bound.session_id
        self.fake.swallow[sid] = 1
        sent = self.host.prompt(sid, "go", "p-1")
        self.assertEqual(sent.state, "unknown", sent.detail)
        self.assertTrue(sent.holds_slot)
        self.assertEqual(len([one for one in self.fake.requests
                              if one["route"] == "prompt"]), 1,
                         "the prompt was sent again while the question was open")

    def test_a_swallowed_prompt_is_sent_once_more_after_the_wait(self):
        self.host.settle_s = 0.0
        bound = self.bind()
        sid = bound.session_id
        self.fake.swallow[sid] = 1
        sent = self.host.prompt(sid, "go", "p-1")
        self.assertEqual(sent.state, "done", sent.detail)
        self.fake.finish(sid)
        self.assertEqual(len(self.fake.turns_for("p-1")), 1,
                         "the resent prompt ran twice")

    def test_a_prompt_that_landed_with_a_lost_reply_runs_once(self):
        bound = self.bind()
        sid = bound.session_id
        self.fake.swallow[sid] = 1
        self.fake.sessions[sid]["active"] = {
            "turn_id": "turn_x", "prompt_id": "p-1", "status": "running",
            "content": [], "items": [{"type": "user_message", "status": "running",
                                      "prompt_ids": ["p-1"]}]}
        sent = self.host.prompt(sid, "go", "p-1")
        self.assertEqual(sent.state, "done")
        self.assertIn("settled by the look-up", sent.detail)


class Race(Base):
    def test_two_children_one_slot_one_starts(self):
        class OneSlot:
            def __init__(inner):
                inner.held = {}

            def take(inner, lane, session_id, agent, ttl_seconds, lease_id=None):
                if len(inner.held) >= 1:
                    raise ifc.InterfaceRefused("slots", "take", ifc.CAP_EXCEEDED,
                                               "the cap is reached")
                slot = ifc.SlotLease(slot_id="slot-1", lane=lane,
                                     session_id=session_id, agent=agent)
                inner.held[slot.slot_id] = session_id
                return slot

            def release(inner, slot_id, session_id):
                inner.held.pop(slot_id, None)

        gate = OneSlot()
        self.host.slots = gate
        first = self.bind(lane="s1/lane", scope="s1/lane")
        self.assertEqual(first.state, "done")
        second = self.bind(lane="s1/lane/b", scope="s1/lane/b",
                           lease=self.lease("s1/lane/b"))
        self.assertEqual(second.state, "not_done")
        self.assertEqual(second.code, ifc.CAP_EXCEEDED)
        self.assertEqual(self.fake.creates, 1)

    def test_a_wake_takes_a_slot_first(self):
        gate = session_host.SlotGate(self.leases)
        self.host.slots = gate
        bound = self.bind()
        sent = self.host.wake(bound.session_id, "again", "p-9", lane="s1/lane",
                              slot_key="s1/wake",
                              lease_id=self.lease("s1/wake").lease_id)
        self.assertEqual(sent.state, "done")
        self.assertTrue(sent.holds_slot)
        self.assertEqual(len(self.leases.held_slots("s1/lane")), 2,
                         "the bind's slot and the wake's are both held")
        self.assertIn(sent.slot_id,
                      [one.slot_id for one in self.leases.held_slots("s1/lane")])


class Outage(Base):
    def test_a_refused_connection_is_not_done_and_the_return_needs_the_row(
            self):
        """H6: a connection refused before the first byte is not_done."""
        bound = self.bind()
        self.fake.stop()
        sent = self.host.prompt(bound.session_id, "go", "p-1")
        self.assertEqual(sent.state, "not_done", sent.detail)
        self.assertIn("refused before a byte", sent.detail)
        self.assertFalse(sent.holds_slot)
        self.assertIn("host_unreachable", [kind for kind, _ in self.pages])
        other = fake_host.FakeHost(server_id="srv-b", token=TOKEN).start()
        self.addCleanup(other.stop)
        self.publish(other, name="b.json")
        (self.root / "host.json").unlink()
        sent = self.host.prompt(bound.session_id, "go", "p-1")
        self.assertEqual(sent.state, "not_done")
        self.assertEqual(sent.code, ifc.CHECK_REFUSED,
                         "a session of srv-a was prompted on srv-b")
        self.assertEqual([one for one in other.requests
                          if one["route"] == "prompt"], [])


class Bootstrap(Base):
    def test_a_session_in_neither_list_is_named_even_without_a_lease(self):
        self.fake.add("session_b1", ">> s1/lane", {"lease_id": "lease-b1"})
        entries = [{"name": ">> s1/lane", "host_session_id": "session_b1",
                    "bootstrap_line": 1}]
        first = self.host.bootstrap(entries)
        self.assertEqual([one["sid"] for one in first["imported"]],
                         ["session_b1"])
        self.fake.delete("session_b1")
        self.fake.add("session_stray", ">> s1/stray")
        self.conn.execute("INSERT INTO sessions(sid, name, state) "
                          "VALUES('session_ghost', 's1/ghost', 'imported')")
        self.conn.commit()
        again = self.host.bootstrap(entries)
        named = {one["session_id"]: one["where"] for one in again["named"]}
        self.assertEqual(named.get("session_b1"), "the file but not the host")
        self.assertEqual(named.get("session_ghost"),
                         "neither the file nor the host")
        self.assertEqual(named.get("session_stray"),
                         "the host but neither the file nor the table")


class Row662(Base):
    def test_swallowed_prompt_and_deleted_session(self):
        self.host.settle_s = 0.0
        bound = self.bind()
        sid = bound.session_id
        self.fake.swallow[sid] = 1
        self.assertEqual(self.host.prompt(sid, "go", "p-1").state, "done")
        self.fake.finish(sid)
        self.assertEqual(len(self.fake.turns_for("p-1")), 1)
        row = self.row(sid)
        self.fake.delete(sid)
        again = self.host.ensure(row, self.lease("s1/lane/2").lease_id,
                                 slot_key="s1/lane/2")
        self.assertTrue(again.recreated)
        self.assertNotEqual(again.session_id, sid)
        self.assertEqual(self.row(sid)["state"], "missing")
        self.assertEqual(self.row(again.session_id)["state"], "active")


class Row667(Base):
    def test_each_owner_sentence(self):
        first = self.bind(lane="s1/lane")
        self.assertEqual(self.row(first.session_id)["host_instance_id"],
                         "srv-a")
        self.assertEqual(self.row(first.session_id)["host_session_id"],
                         first.session_id)
        child = self.host.bind("s1/lane", self.lease("s1/lane/c").lease_id,
                               "s1/lane/c", parent_sid=first.session_id,
                               parent_title=">> s1/lane")
        self.assertEqual(child.title, ">> >> s1/lane")
        self.fake.lose_on = ("create", "after")
        lost = self.bind(lane="s1/other", scope="s1/other")
        self.assertTrue(lost.reconciled)
        self.assertEqual(len([one for one in self.fake.sessions.values()
                              if one["title"] == ">> s1/other"]), 1)
        before = len(self.fake.requests)
        self.assertEqual(self.host.prompt(first.session_id, "go", "p-1",
                                          bearer="nope").code,
                         ifc.CHECK_REFUSED)
        self.assertEqual(len(self.fake.requests), before)
        self.host.prompt(child.session_id, "go", "p-2")
        steered = self.host.steer(child.session_id, "hurry", "p-3")
        self.assertEqual(steered.state, "done")
        self.assertEqual(session_host.API_VERSION,
                         host_api_table.load()["api"]["version"])


class Instances(Base):
    def test_an_empty_or_foreign_record_beside_a_live_one_is_skipped(self):
        (self.root / "empty.json").write_text("", encoding="utf-8")
        (self.root / "foreign.json").write_text(json.dumps(
            {"server_id": "srv-x", "product": "another-product",
             "host": "127.0.0.1", "port": 1, "pid": os.getpid()}),
            encoding="utf-8")
        (self.root / "tmp.json.tmp").write_text("{}", encoding="utf-8")
        instance = self.instances.read()
        self.assertEqual(instance.server_id, "srv-a")
        self.assertIn("empty.json: empty", self.instances.skipped,
                      "an empty record was not named empty")

    def test_no_live_record_refuses_and_a_second_live_one_refuses(self):
        (self.root / "host.json").unlink()
        with self.assertRaises(host_instances.HostRefused) as caught:
            self.instances.read()
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)
        record = {"server_id": "srv-a", "host_version": "2.10.2",
                  "product": "kimi-code-desktop", "host": "127.0.0.1",
                  "port": self.fake.port, "pid": os.getpid(),
                  "started_at": 1, "heartbeat_at": int(time.time() * 1000)}
        (self.root / "a.json").write_text(json.dumps(record), encoding="utf-8")
        (self.root / "b.json").write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(host_instances.HostRefused) as caught:
            self.instances.read()
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        record["server_id"] = "srv-b"
        record["heartbeat_at"] = int(time.time() * 1000) + 5
        record["heartbeat_at"] = int(time.time() * 1000) - 1000
        (self.root / "b.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(self.instances.read().server_id, "srv-a")


class Review2(Base):
    """The scenes review 2 named, each one observation."""

    def test_b4_a_look_up_pages_through_more_than_a_page_of_sessions(self):
        for index in range(120):
            self.fake.add("session_p%03d" % index, ">> s1/other",
                          {"lease_id": "lease-p%03d" % index})
        self.fake.page_size_cap = 100
        held = self.lease("s1/lane")
        bound = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        self.assertEqual(bound.state, "done", bound.detail)
        self.assertEqual(self.fake.creates, 1,
                         "the lease was not found behind the second page")
        view = self.host.lane_view("s1/other")
        self.assertEqual(view["state"], "unknown",
                         "120 sessions with one title are not one session")

    def test_b7_a_used_prompt_id_is_landed_not_refused(self):
        bound = self.bind()
        first = self.host.prompt(bound.session_id, "go", "p-1")
        self.assertEqual(first.state, "done")
        self.fake.swallow[bound.session_id] = 0
        again = self.host.prompt(bound.session_id, "go again", "p-1")
        self.assertEqual(again.state, "done",
                         "40927 was read as a refusal")
        self.assertIn("landed", again.detail)

    def test_b5_a_lost_answer_before_the_act_is_unknown_and_keeps_the_slot(self):
        bound = self.bind()
        self.fake.lose_on = ("prompt", "before")
        sent = self.host.prompt(bound.session_id, "go", "p-1")
        self.assertEqual(sent.state, "unknown")
        self.assertTrue(sent.holds_slot)
        self.assertFalse(self.fake.prompts_seen("p-1"),
                         "nothing was sent, so nothing landed")

    def test_b1_an_idle_session_answers_cancelled_false_and_the_stop_is_quiet(
            self):
        import stop as stop_module
        bound = self.bind()
        report = stop_module.stop(self.host, [{"sid": bound.session_id}],
                                  wait=lambda seconds: None, deadline_s=1.0)
        self.assertTrue(report["quiet"])
        self.assertEqual(report["notes"], [])

    def test_b3_a_process_with_no_readable_creation_time_is_never_quiet(self):
        """H4: stop() itself, with a recorded process whose time cannot be read."""
        import stop as stop_module
        bound = self.bind()
        observed = [{"sid": bound.session_id, "pid": os.getpid(),
                     "created_at": None}]
        with self.assertRaises(stop_module.StopRefused) as caught:
            stop_module.stop(self.host, [{"sid": bound.session_id}],
                             observed=observed, wait=lambda seconds: None,
                             deadline_s=0.5)
        self.assertIn("creation time cannot be read", str(caught.exception))
        self.assertFalse(stop_module.alive(ifc.ProcessIdentity(os.getpid(),
                                                              None)))

    def test_the_lane_view_is_found_absent_or_unknown(self):
        bound = self.bind(lane="s1/lane")
        found = self.host.lane_view("s1/lane")
        self.assertEqual(found["state"], "found")
        self.assertEqual(found["session_id"], bound.session_id)
        self.assertEqual(found["activity"], "idle")
        self.assertFalse(found["has_queue"])
        self.assertIsNone(found["model"],
                          "the description gives no model on a session")
        self.assertEqual(self.host.lane_view("s1/nothere")["state"], "absent")
        self.fake.outage = True
        self.assertEqual(self.host.lane_view("s1/lane")["state"], "unknown")


class PageOver(Base):
    def test_a_listing_over_a_page_finds_a_session_on_the_second_page(self):
        for index in range(105):
            self.fake.add("session_a%03d" % index, ">> s1/bulk")
        self.fake.page_size_cap = 100
        late = self.fake.add("session_late", ">> s1/late",
                             {"lease_id": "lease-late"})
        items = self.host.list_sessions()
        self.assertEqual(len(items), 106, "the listing stopped at one page")
        self.assertIn(late, [one.session_id for one in items])


class Versions(Base):
    """V1 to V4: both host versions, the answer rule, and an unknown version."""

    def _two(self, version):
        self.fake.stop()
        self.fake = fake_host.FakeHost(host_version=version,
                                       token=TOKEN).start()
        self.addCleanup(self.fake.stop)
        self.publish(self.fake)
        self.host.transport = session_host.HTTPTransport(limit=5.0)

    def _accept(self, data):
        return self.host._accept("prompt", "session_x", "p-1", data)

    def test_the_table_names_both_versions(self):
        self.assertEqual(sorted(session_host.API_VERSIONS),
                         ["2.10.2", "2.11.0"])
        self.assertIn("2.10.2",
                      session_host.CALLS["prompt"].get("answer_by_version", {}))

    def test_the_answer_rule_of_2110(self):
        taken = {"prompt_id": "p-1", "user_message_id": "m",
                 "content": [], "created_at": 1, "submitted": True,
                 "status": "queued"}
        self.assertEqual(self._accept(taken).state, "done")
        only = {"prompt_id": "p-1", "user_message_id": "m", "content": [],
                "created_at": 1, "submitted": True}
        self.assertEqual(self._accept(only).state, "done",
                         "submitted alone says taken")
        false = dict(only, submitted=False)
        self.assertEqual(self._accept(false).state, "unknown",
                         "submitted:false is UNKNOWN, never a guess")
        aborted = {"prompt_id": "p-1", "user_message_id": "m", "content": [],
                   "created_at": 1, "submitted": True, "aborted": True}
        self.assertEqual(self._accept(aborted).state, "unknown",
                         "aborted:true goes to the look-up")
        self.assertEqual(self._accept({"prompt_id": "p-1"}).state, "unknown")

    def test_the_answer_rule_of_2102(self):
        taken = {"prompt_id": "p-1", "user_message_id": "m", "content": [],
                 "created_at": 1, "status": "running", "accepted_as": "turn"}
        self.assertEqual(self._accept(taken).state, "done")
        queued = dict(taken, status="queued", accepted_as="queue")
        self.assertEqual(self._accept(queued).state, "done")
        failed = dict(taken, status="failed")
        self.assertEqual(self._accept(failed).state, "not_done",
                         "a failed status is the one doubt-free not_done")

    def test_both_versions_over_the_wire(self):
        for index, version in enumerate(("2.10.2", "2.11.0")):
            self.fake.host_version = version
            bound = self.bind(lane="s1/lane%d" % index,
                              scope="s1/lane%d" % index)
            sent = self.host.prompt(bound.session_id, "go",
                                    "p-%d" % (index + 1))
            self.assertEqual(sent.state, "done", f"{version}: {sent.detail}")
            self.fake.finish(bound.session_id)

    def test_an_unknown_host_version_pages_once_and_refuses_writes(self):
        bound = self.bind(lane="s1/lane")
        self.fake.host_version = "2.99.0"
        meta = self.host.meta()
        self.assertEqual(meta.get("server_version"), "2.99.0")
        self.host.meta()
        pages = [kind for kind, _ in self.pages]
        self.assertEqual(pages.count("host_version_unknown"), 1,
                         "the version page came once per call")
        self.assertEqual(self.host.lane_view("s1/lane")["state"], "found",
                         "reads go on under an unknown version")
        refused = self.host.prompt(bound.session_id, "go", "p-1")
        self.assertEqual(refused.state, "not_done")
        self.assertEqual(refused.code, ifc.CHECK_REFUSED)
        made = self.bind(lane="s1/other", scope="s1/other")
        self.assertEqual(made.state, "not_done")
        self.assertEqual(self.host.cancel(bound.session_id).state, "not_done")


class SlotTable(Base):
    """H6: the slot table's rows, and a random walk over them."""

    def test_the_table_has_a_row_for_every_ruled_transition(self):
        rows = {(state, event) for state, event, _ in session_host.SLOT_TABLE}
        for ruled in (("fresh", "start"),
                      ("slot_taken", "create_done_readback_lost"),
                      ("unknown", "never_landed_after_settle"),
                      ("fresh", "lookup_found"),
                      ("fresh", "lookup_failed"),
                      ("fresh", "connection_refused"),
                      ("done", "wake_unknown"),
                      ("unknown", "restart_lookup_found")):
            self.assertIn(ruled, rows)
        for state, event, (state_to, slot, record) in \
                session_host.SLOT_TABLE:
            self.assertIn(state_to, ("slot_taken", "adopted", "unknown",
                                     "not_done", "done"))
            self.assertIn(slot, ("held", "freed", "own_or_new", "none"))
            self.assertIn(record, ("creating", "created", "not_created",
                                   "unknown", "record_closed"))

    def test_a_wake_finds_the_prompt_and_takes_no_slot(self):
        held = self.lease("s1/lane")
        bound = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        self.assertEqual(self.host.prompt(bound.session_id, "go", "p-1").state,
                         "done")
        self.fake.swallow[bound.session_id] = 1
        held_before = len(self.leases.held_slots("s1/lane"))
        again = self.host.wake(bound.session_id, "go", "p-1",
                               lane="s1/lane", slot_key="s1/lane",
                               lease_id=held.lease_id)
        self.assertEqual(again.state, "done")
        self.assertIn("look-up", again.detail)
        self.assertEqual(len(self.leases.held_slots("s1/lane")), held_before,
                         "a landed wake took another slot")

    def test_a_never_landed_create_closes_its_record_and_frees_the_slot(self):
        self.host.settle_s = 0.0
        self.fake.lose_on = ("create", "after")
        self.fake.delay_listings = 99
        held = self.lease("s1/lane")
        first = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        self.assertEqual(first.state, "not_done", first.detail)
        self.assertIn("did not land", first.detail)
        self.assertEqual(self.leases.held_slots("s1/lane"), [],
                         "a create that never landed kept its slot")
        self.fake.delay_listings = 0
        second = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        self.assertEqual(second.state, "done", second.detail)
        self.assertEqual(self.fake.creates, 2, "the second send never happened")

    def test_a_random_walk_keeps_one_session_and_one_slot_per_lane(self):
        import random
        rng = random.Random(20261224)
        lanes = ["s1/a", "s1/b", "s1/c"]
        self.host.settle_s = 0.0
        for step in range(1000):
            lane = lanes[rng.randrange(len(lanes))]
            scope = lane
            held = None
            try:
                held = self.leases.acquire("session", scope, "gov", (), 600)
            except ifc.InterfaceRefused:
                held = None
            action = rng.choice(("bind", "bind", "wake", "restart", "rename",
                                 "archive", "reconcile"))
            try:
                if action == "bind" and held is not None:
                    fault = rng.choice(("clean", "clean", "lost-readback",
                                        "never-lands", "refused"))
                    self.fake.lose_on = (("create", "after")
                                         if fault != "clean" else None)
                    self.fake.delay_listings = (99 if fault == "never-lands"
                                                else 0)
                    if fault == "lost-readback":
                        real = self.host.session
                        self.host.session = lambda sid, instance=None: (
                            _ for _ in ()).throw(
                            session_host.SessionHostRefused(
                                "session", ifc.ADAPTER_UNKNOWN, "lost",
                                interface="session_host"))
                        try:
                            self.host.bind(lane, held.lease_id, scope)
                        finally:
                            self.host.session = real
                    else:
                        self.host.bind(lane, held.lease_id, scope)
                elif action == "reconcile" and held is not None:
                    self.host.reconcile(held.lease_id, lane=lane,
                                        slot_key=scope)
                elif action == "wake":
                    view = self.host.lane_view(lane)
                    if view["state"] == "found" and held is not None:
                        self.host.wake(view["session_id"], "go",
                                       "p-%d" % step, lane=lane,
                                       slot_key=scope,
                                       lease_id=held.lease_id)
                elif action == "restart":
                    self.fake.restart()
                    self.publish(self.fake)
                elif action == "rename" and held is not None:
                    view = self.host.lane_view(lane)
                    if view["state"] == "found":
                        self.host.rename(view["session_id"],
                                         session_host.title_for(lane))
                elif action == "archive":
                    self.fake.add("session_hidden", ">> s1/hidden",
                                  archived=True)
            except session_host.SessionHostRefused:
                pass
            finally:
                self.fake.lose_on = None
                self.fake.delay_listings = 0
            view = self.host.lane_view(lane)
            self.assertIn(view["state"], ("found", "absent", "unknown"))
            live = [one for one in self.fake.sessions.values()
                    if (one["metadata"] or {}).get("lane") == lane
                    and not one["archived"]]
            self.assertLessEqual(len(live), 1,
                                 f"two live sessions on {lane} at {step}")
            if live:
                self.assertNotEqual(view["state"], "absent",
                                    f"{lane} reads absent while one lives")
            slots = self.leases.held_slots(lane)
            self.assertLessEqual(len(slots), 1,
                                 f"two slots on {lane} at {step}")
            if slots and not live and view["state"] == "found":
                pass


class Notes(Base):
    """H7: ensure moves the row, and a bearer that is not text is typed."""

    def test_ensure_moves_the_row_to_the_new_instance(self):
        bound = self.bind()
        self.conn.execute("UPDATE sessions SET host_instance_id='srv-old' "
                          "WHERE sid=?", (bound.session_id,))
        self.conn.commit()
        row = self.row(bound.session_id)
        again = self.host.ensure(row, self.lease("s1/lane/2").lease_id,
                                 slot_key="s1/lane/2")
        self.assertEqual(again.state, "done")
        self.assertEqual(self.row(bound.session_id)["host_instance_id"],
                         "srv-a", "ensure left the old instance on the row")

    def test_a_bearer_that_is_not_text_is_refused_typed(self):
        bound = self.bind()
        before = len(self.fake.requests)
        sent = self.host.prompt(bound.session_id, "go", "p-1",
                                bearer="tökén-that-is-not-ascii")
        self.assertEqual(sent.state, "not_done")
        self.assertEqual(sent.code, ifc.CHECK_REFUSED)
        self.assertEqual(len(self.fake.requests), before)


class SlotsByFault(Base):
    """K4 and K5, on bind()/reconcile() with faults of the strict fake."""

    def test_k4_a_read_back_lost_after_a_done_create_is_unknown_and_kept(self):
        bound_lease = self.lease("s1/lane")
        self.host.conn = self.conn
        real = self.host.session

        def lost(sid, instance=None):
            raise session_host.SessionHostRefused(
                "session", ifc.ADAPTER_UNKNOWN, "the read-back was lost",
                interface="session_host")

        self.host.session = lost
        try:
            made = self.host.bind("s1/lane", bound_lease.lease_id, "s1/lane")
        finally:
            self.host.session = real
        self.assertEqual(made.state, "unknown", made.detail)
        self.assertTrue(made.holds_slot, "a lost read-back freed the slot")
        self.assertEqual(len(self.fake.sessions), 1)
        self.assertEqual([one.slot_id for one in
                          self.leases.held_slots("s1/lane")],
                         [made.slot_id])
        phases = self.intents(bound_lease.lease_id)
        self.assertIn("unknown", phases)
        self.assertNotIn("not_created", phases,
                         "the record says the create failed while it lives")
        adopted = self.host.reconcile(bound_lease.lease_id, lane="s1/lane",
                                      slot_key="s1/lane", wait=False)
        self.assertEqual(adopted.state, "done")
        self.assertEqual(adopted.session_id, made.session_id)

    def test_k5_a_never_landed_create_closes_the_record_and_frees_the_slot(
            self):
        self.host.settle_s = 0.0
        self.fake.lose_on = ("create", "after")
        self.fake.delay_listings = 99
        held = self.lease("s1/lane")
        try:
            first = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        finally:
            self.fake.lose_on = None
        self.assertEqual(first.state, "not_done", first.detail)
        self.assertIn("did not land", first.detail)
        self.assertEqual(self.leases.held_slots("s1/lane"), [],
                         "the never-landed create kept its slot")
        self.fake.delay_listings = 0
        second = self.host.bind("s1/lane", held.lease_id, "s1/lane")
        self.assertEqual(second.state, "done", second.detail)
        self.assertEqual(self.fake.creates, 2)


class UntypedFourOhFour(Base):
    def test_k3_a_404_that_is_not_the_envelope_is_a_failed_read(self):
        import stop as stop_module
        bound = self.bind()
        self.host.prompt(bound.session_id, "go", "p-1")
        real = self.host.transport

        def html_404(instance, method, path, body, headers):
            if "/sessions/" in path and ":cancel" not in path:
                return session_host._Answer(404, {}, "<html>not found</html>")
            return real(instance, method, path, body, headers)

        self.host.transport = html_404
        with self.assertRaises(stop_module.StopRefused) as caught:
            stop_module.stop(self.host, [{"sid": bound.session_id}],
                             wait=lambda seconds: None, deadline_s=0.5)
        self.assertIn("read failed", str(caught.exception))
