#!/usr/bin/env python3
"""P3 (S7a-A): the SessionHost adapter against a fake host (SES-1).

Invented ids, ports and tokens only; no test starts or stops a host and no test
reads the real instance directory. Every lease and row is in a temp store.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))

import fake_host  # noqa: E402
import host_instances  # noqa: E402
import interfaces as ifc  # noqa: E402
import session_host  # noqa: E402
import state_schema as schema  # noqa: E402
from lease_store import LeaseStore  # noqa: E402


def an_instance(instance_id="inst-a", port=7101, token="tok-one",
                created_at=None, pid=None):
    """A published instance that is this very process, unless told otherwise."""
    pid = os.getpid() if pid is None else pid
    return host_instances.Instance(
        instance_id=instance_id, pid=pid,
        created_at=created_at if created_at is not None
        else ifc.process_creation_time(pid),
        port=port, version="2.10.1", token=token,
        path="<memory>", started_at="2026-12-24T00:00:00+00:00")


class Fixed:
    """An instance reader whose one instance is what the test says it is."""

    def __init__(self, instance, fail=None):
        self.instance = instance
        self.fail = fail
        self.reads = 0

    def read(self):
        self.reads += 1
        if self.fail:
            raise session_host.SessionHostRefused("read", self.fail, "seeded")
        return self.instance

    def alive(self, instance):
        return host_instances.alive(instance)


class OneSlot:
    """A slot gate with one slot: the last-slot race, without P2's meter."""

    def __init__(self, capacity=1):
        self.capacity = capacity
        self.held = {}
        self.taken = []

    def take(self, lane, session_id, agent, ttl_seconds, lease_id=None):
        self.taken.append((lane, session_id, lease_id))
        if len(self.held) >= self.capacity:
            raise ifc.InterfaceRefused("slots", "take", ifc.CAP_EXCEEDED,
                                       "the cap is reached")
        slot = ifc.SlotLease(slot_id="slot-%d" % (len(self.held) + 1), lane=lane,
                             session_id=session_id, agent=agent,
                             taken_at="2026-12-24T00:00:00+00:00")
        self.held[slot.slot_id] = session_id
        return slot

    def release(self, slot_id, session_id):
        self.held.pop(slot_id, None)
        return slot_id


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s7a-sh-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "control.db"
        self.conn = schema.open_control(self.db, create=True)
        self.addCleanup(self.conn.close)
        self.leases = LeaseStore(self.db)
        self.addCleanup(self.leases.close)
        self.instance = an_instance()
        self.fake = fake_host.FakeHost(self.instance)
        self.pages = []
        self.waits = []
        self.reader = Fixed(self.instance)
        self.host = session_host.SessionHost(
            self.reader, self.fake, conn=self.conn,
            slots=session_host.SlotGate(self.leases),
            pages=lambda kind, payload: self.pages.append((kind, payload)),
            wait=self.waits.append)

    # -- helpers ----------------------------------------------------------
    def lease(self, scope="s1/lane", owner="gov", ttl=600):
        return self.leases.acquire("session", scope, owner, (), ttl)

    def bind(self, lane="s1/lane", title="s1/lane", scope="s1/lane", **kw):
        held = self.lease(scope)
        return self.host.bind(lane, title, held.lease_id, scope, **kw)

    def row(self, sid):
        found = self.conn.execute("SELECT * FROM sessions WHERE sid=?",
                                  (sid,)).fetchone()
        return None if found is None else dict(found)

    def calls(self, name):
        return [one for one in self.fake.requests if one["call"] == name]


class Contract(Base):
    def test_the_fake_host_and_the_adapter_carry_one_table(self):
        self.assertEqual(session_host.ENDPOINTS, fake_host.SHAPES,
                         "an endpoint shape changed on one side only")

    def test_every_call_the_adapter_makes_is_a_table_row(self):
        binding = self.bind()
        sid = binding.session_id
        self.host.status()
        self.host.read_session(sid)
        self.host.rename(sid, "s1/lane")
        self.host.prompt(sid, "go", "p-1")
        self.host.prompt(sid, "go on", "p-2")
        self.host.steer(sid, "hurry", "p-3")
        self.host.abort(sid, "p-2")
        self.host.activity(sid)
        self.host.turns(sid)
        self.host.cancel(sid)
        self.assertEqual(self.host.list_sessions()[0].session_id, sid)
        used = {one["call"] for one in self.fake.requests}
        self.assertEqual(used, set(session_host.ENDPOINTS),
                         "the adapter used a row outside the table")
        for row in self.fake.requests:
            required = session_host.ENDPOINTS[row["call"]][2]
            self.assertEqual(set(row["keys"]) & set(required), set(required),
                             row)


class Names(Base):
    def test_a_child_is_the_parent_name_prefixed(self):
        self.assertEqual(session_host.child_name("s1/lane"), ">> s1/lane")
        self.assertEqual(session_host.child_name(">> s1/lane"), ">> >> s1/lane")
        parent = self.bind(lane="s1/lane", title="s1/lane")
        child_lease = self.lease("s1/lane/child")
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.bind("s1/lane", "s1/lane/child", child_lease.lease_id,
                           "s1/lane/child", parent_sid=parent.session_id,
                           parent_name="s1/lane")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertEqual(self.fake.creates, 1, "a wrong child name created one")
        child = self.host.bind("s1/lane", ">> s1/lane", child_lease.lease_id,
                               "s1/lane/child", parent_sid=parent.session_id,
                               parent_name="s1/lane")
        self.assertEqual(child.title, ">> s1/lane")
        self.assertEqual(self.row(child.session_id)["parent_sid"],
                         parent.session_id)


class Bind(Base):
    def test_every_start_records_instance_session_and_name(self):
        made = self.bind(lane="s1/lane", title="s1/lane")
        self.assertTrue(made.ok)
        row = self.row(made.session_id)
        self.assertIsNotNone(row)
        for field in ("sid", "name", "lane", "sprint", "host_instance_id",
                      "host_session_id", "lease_id", "imported_at",
                      "read_back", "state"):
            self.assertTrue(row[field], f"{field} is empty in the row")
        self.assertEqual(row["host_instance_id"], "inst-a")
        self.assertEqual(row["host_session_id"], made.session_id)
        self.assertEqual(row["lane"], "lane")
        self.assertEqual(row["sprint"], "s1")
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["read_back"], "s1/lane",
                         "the row's read_back is not the host's own answer")
        self.assertEqual(made.read_back, "s1/lane")
        host_reads = [one for one in self.fake.requests
                      if one["call"] == "read"]
        self.assertEqual(len(host_reads), 1, "the name was never read back")

    def test_a_start_without_a_held_lease_writes_no_row(self):
        self.host.slots = OneSlot()
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.bind("s1/lane", "s1/lane", "lease-ghost", "s1/ghost")
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_HELD)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(self.fake.creates, 1,
                         "the create is the host's act; the row is refused")
        self.assertEqual(self.host.slots.held, {},
                         "the slot of a refused start stayed taken")


class Guard(Base):
    def test_a_stale_instance_or_wrong_bearer_sends_nothing(self):
        made = self.bind()
        before = len(self.fake.requests)
        self.reader.instance = an_instance(instance_id="inst-b", port=7102,
                                           token="tok-two")
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.prompt(made.session_id, "go", "p-1")
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertEqual(len(self.fake.requests), before,
                         "a prompt went to the stale instance")
        self.reader.instance = self.instance
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.prompt(made.session_id, "go", "p-1", bearer="tok-two")
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertEqual(len(self.fake.requests), before,
                         "a prompt went out with a wrong bearer")
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.steer(made.session_id, "hurry", "p-2", bearer="tok-two")
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        for text in (str(caught.exception), repr(self.instance),
                     repr(self.host.bound_to()),
                     self.conn.execute("SELECT * FROM sessions").fetchone()
                     and repr(dict(self.conn.execute(
                         "SELECT * FROM sessions").fetchone())),
                     self.fake.written()):
            self.assertNotIn("tok-one", text or "")
            self.assertNotIn("tok-two", text or "")


class Prompts(Base):
    def test_a_prompt_takes_its_governor_id_and_a_steer_its_turn(self):
        made = self.bind()
        sid = made.session_id
        other = self.bind(title="s1/other", scope="s1/other").session_id
        self.host.prompt(sid, "go", "p-1")
        self.host.prompt(other, "go", "p-2")
        self.host.steer(sid, "hurry", "p-3")
        self.assertEqual(self.fake.running[sid]["prompt_id"], "p-1")
        self.assertEqual([one["prompt_id"]
                          for one in self.fake.running[sid]["steers"]], ["p-3"])
        self.assertEqual(self.fake.running[other]["steers"], [],
                         "a steer reached another session's turn")
        self.assertEqual(self.calls("steer")[0]["keys"],
                         ["prompt_id", "text"])

    def test_a_queued_prompt_is_aborted_by_its_id_and_a_running_one_is_not(
            self):
        made = self.bind()
        sid = made.session_id
        self.host.prompt(sid, "first", "p-1")
        self.host.prompt(sid, "second", "p-2")
        self.assertEqual(self.host.activity(sid).queued, ("p-2",))
        answer = self.host.abort(sid, "p-2")
        self.assertTrue(answer["aborted"])
        self.assertEqual(self.host.activity(sid).queued, ())
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.abort(sid, "p-1")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.abort(sid, "p-none")
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)

    def test_cancel_ends_the_turn_and_leaves_a_queued_prompt(self):
        made = self.bind()
        sid = made.session_id
        self.host.prompt(sid, "first", "p-1")
        self.host.prompt(sid, "second", "p-2")
        self.host.cancel(sid)
        state = self.host.activity(sid)
        self.assertEqual(state.activity, "idle")
        self.assertEqual(state.queued, ("p-2",),
                         "the queued prompt is the stop's first act (P4)")
        self.assertEqual([one["state"] for one in self.host.turns(sid)],
                         ["cancelled"])


class Routing:
    """A transport that sends each call to the fake published under its id."""

    def __init__(self, *fakes):
        self.hosts = {one.instance.instance_id: one for one in fakes}

    def add(self, fake):
        self.hosts[fake.instance.instance_id] = fake
        return fake

    def __call__(self, instance, method, path, body, headers):
        return self.hosts[instance.instance_id](instance, method, path, body,
                                                 headers)


class Recover(Base):
    def test_a_lost_create_reply_makes_no_second_session(self):
        self.fake.lose_create_reply = True
        self.fake.delay_listings = 2          # empty first look-up
        seen_at_wait = []
        self.host.wait = lambda seconds: seen_at_wait.append(
            (seconds, len(self.fake.sessions), len(self.fake.pending)))
        made = self.bind(lane="s1/lane", title="s1/lane")
        self.assertTrue(made.ok)
        self.assertTrue(made.reconciled)
        self.assertTrue(made.waited)
        self.assertEqual(self.fake.creates, 1,
                         "a second session was created after the lost reply")
        self.assertEqual([one[0] for one in seen_at_wait],
                         [session_host.RECONCILE_WAIT_S],
                         "the wait was not the stated one, or not before the "
                         "second look-up")
        self.assertEqual(seen_at_wait[0][1], 0,
                         "the first look-up already had the session")
        self.assertEqual(self.row(made.session_id)["read_back"], "s1/lane")

    def test_a_governor_stop_between_create_and_commit_reconciles_the_same_one(
            self):
        held = self.lease("s1/lane")
        self.host.create("s1/lane", {"lease_id": held.lease_id,
                                     "lane": "s1/lane",
                                     "session_key": "s1/lane"})
        restarted = session_host.SessionHost(
            self.reader, self.fake, conn=self.conn,
            slots=session_host.SlotGate(self.leases),
            pages=lambda kind, payload: self.pages.append((kind, payload)),
            wait=self.waits.append)
        made = restarted.reconcile(held.lease_id, lane="s1/lane",
                                   slot_key="s1/lane", wait=False)
        self.assertTrue(made.ok)
        self.assertTrue(made.reconciled)
        self.assertEqual(self.fake.creates, 1)
        self.assertEqual(self.row(made.session_id)["lease_id"], held.lease_id)

    def test_two_sessions_on_one_lease_id_are_refused_not_adopted(self):
        held = self.lease("s1/lane")
        self.fake.add("hs-dup-1", "s1/lane", {"lease_id": held.lease_id})
        self.fake.add("hs-dup-2", "s1/lane", {"lease_id": held.lease_id})
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.reconcile(held.lease_id, lane="s1/lane")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM sessions").fetchone()[0], 0)

    def test_an_unresolved_create_holds_the_slot(self):
        self.fake.lose_create_reply = True
        self.fake.delay_listings = 9          # it never lands inside the wait
        made = self.bind(lane="s1/lane", title="s1/lane")
        self.assertFalse(made.ok)
        self.assertTrue(made.unresolved, "the binding reads complete")
        self.assertEqual(made.code, ifc.ADAPTER_UNKNOWN)
        held = self.leases.held_slots("s1/lane")
        self.assertEqual([one.slot_id for one in held], [made.slot_id],
                         "the slot of an unresolved create was given back")
        self.assertEqual(self.row(made.session_id or ""), None)
        self.assertIn("create_unresolved", [kind for kind, _ in self.pages])


class Race(Base):
    def test_two_children_one_slot_one_starts(self):
        gate = OneSlot()
        second = {}

        def other_child():
            try:
                self.host.bind("s1/lane", ">> s1/lane", self.lease(
                    "s1/lane/b").lease_id, "s1/lane/b", parent_sid=None,
                    parent_name="s1/lane")
            except session_host.SessionHostRefused as exc:
                second["code"] = exc.code

        class Nesting(OneSlot):
            def take(inner, *args, **args_kw):
                slot = OneSlot.take(inner, *args, **args_kw)
                if not inner.fired:
                    inner.fired = True
                    other_child()
                return slot

        nesting = Nesting()
        nesting.fired = False
        self.host.slots = nesting
        held = self.lease("s1/lane")
        made = self.host.bind("s1/lane", ">> s1/lane", held.lease_id,
                             "s1/lane", parent_sid=None,
                             parent_name="s1/lane")
        self.assertTrue(made.ok)
        self.assertEqual(second.get("code"), ifc.CAP_EXCEEDED)
        self.assertEqual(self.fake.creates, 1, "both children started")
        self.assertEqual(len(nesting.held), 1)
        self.assertEqual(gate.held, {})

    def test_a_wake_and_a_create_one_slot_one_starts(self):
        gate = OneSlot()
        self.host.slots = gate
        retained = self.bind(lane="s1/lane", title="s1/lane")
        gate.held.clear()                        # the retained one is idle
        refused = {}

        def wake_while_a_create_takes_it():
            try:
                self.host.wake(retained.session_id, "again", "p-9",
                               lane="s1/lane", slot_key="s1/lane",
                               lease_id=self.lease("s1/wake").lease_id)
            except session_host.SessionHostRefused as exc:
                refused["code"] = exc.code

        class Nesting(OneSlot):
            def take(inner, *args, **args_kw):
                slot = OneSlot.take(inner, *args, **args_kw)
                if not inner.fired:
                    inner.fired = True
                    wake_while_a_create_takes_it()
                return slot

        nesting = Nesting()
        nesting.fired = False
        self.host.slots = nesting
        made = self.host.bind("s1/other", "s1/other",
                              self.lease("s1/other").lease_id, "s1/other")
        self.assertTrue(made.ok)
        self.assertEqual(refused.get("code"), ifc.CAP_EXCEEDED)
        self.assertEqual(len(nesting.held), 1, "both took the last slot")
        self.assertEqual(self.calls("prompt"), [],
                         "the refused wake sent its prompt anyway")


class Outage(Base):
    def test_unreachable_refuses_and_rereads_on_return(self):
        other = fake_host.FakeHost(an_instance(instance_id="inst-b", port=7102,
                                              token="tok-two"))
        routing = Routing(self.fake, other)
        self.host.transport = routing
        made = self.bind()
        before = len(self.fake.requests)
        self.reader.fail = ifc.ADAPTER_UNKNOWN
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.prompt(made.session_id, "go", "p-1")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("host_unreachable", [kind for kind, _ in self.pages],
                      "an unreachable host did not page")
        self.assertEqual(len(self.fake.requests), before)
        # the host comes back as another instance: the old one is refused ...
        self.reader.fail = None
        self.reader.instance = an_instance(instance_id="inst-b", port=7102,
                                          token="tok-two")
        with self.assertRaises(session_host.SessionHostRefused) as caught:
            self.host.prompt(made.session_id, "go", "p-1",
                             instance=self.instance)
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertEqual(other.requests, [])
        # ... and the instance the host publishes now is read again, then used
        other.add(made.session_id, "s1/lane")
        self.host.rebind()
        self.host.prompt(made.session_id, "go", "p-1")
        self.assertEqual([one["call"] for one in other.requests], ["prompt"])
        self.assertEqual(len(self.fake.requests), before,
                         "the old instance got the prompt after the return")


class Bootstrap(Base):
    def test_a_late_create_makes_no_second_session(self):
        self.fake.lose_create_reply = True
        self.fake.delay_listings = 2
        made = self.bind(lane="s1/lane", title="s1/lane")
        self.assertTrue(made.reconciled)
        self.assertEqual(self.fake.creates, 1)
        self.assertEqual(len(self.fake.sessions), 1)

    def test_a_session_in_neither_list_is_named(self):
        self.fake.add("hs-b1", ">> s1/lane", {"lease_id": "lease-b1"})
        self.fake.add("hs-b2", ">> s1/other", {"lease_id": "lease-b2"})
        entries = [{"name": ">> s1/lane", "host_session_id": "hs-b1",
                    "bootstrap_line": 1},
                   {"name": ">> s1/other", "host_session_id": "hs-b2",
                    "bootstrap_line": 2}]
        first = self.host.bootstrap(entries)
        self.assertEqual([one["sid"] for one in first["imported"]],
                         ["hs-b1", "hs-b2"])
        self.assertEqual(first["named"], [])
        self.fake.delete("hs-b2")
        self.fake.add("hs-stray", ">> s1/stray", {"lease_id": "lease-stray"})
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state) VALUES('hs-ghost', "
            "'s1/ghost', 'imported')")
        self.conn.commit()
        again = self.host.bootstrap(entries)
        named = {one["session_id"]: one["where"] for one in again["named"]}
        self.assertEqual(named.get("hs-b2"), "the file but not the host")
        self.assertEqual(named.get("hs-ghost"), "neither the file nor the host")
        self.assertEqual(named.get("hs-stray"),
                         "the host but neither the file nor the table")
        self.assertEqual(again["counts"]["host"], 2)


class Row662(Base):
    def test_retry_swallowed_prompt_deleted_session_and_model(self):
        """SES-1's three sentences; the model one is P5's and is not claimed."""
        made = self.bind()
        sid = made.session_id
        self.fake.swallow[sid] = 1
        sent = self.host.prompt(sid, "go", "p-1")
        self.assertTrue(sent.resent)
        self.assertEqual(sent.sends, 2)
        self.fake.finish(sid)
        self.assertEqual(len(self.fake.turns_for("p-1")), 1,
                         "the swallowed prompt ran twice")
        row = self.row(sid)
        self.fake.delete(sid)
        again = self.host.ensure(row, self.lease("s1/lane/2").lease_id,
                                 slot_key="s1/lane/2")
        self.assertTrue(again.recreated)
        self.assertNotEqual(again.session_id, sid)
        self.assertEqual(self.row(sid)["state"], "missing")
        self.assertEqual(self.row(again.session_id)["state"], "active")
        self.assertEqual(self.fake.creates, 2)


class Row667(Base):
    def test_each_owner_sentence(self):
        """The owner's 2026-12-05 row, one observation per P3 sentence.

        The wake-takes-slot sentence is P2's and the stop is P4's; neither is
        claimed here.
        """
        first = self.bind(lane="s1/lane", title="s1/lane")
        self.assertEqual(self.row(first.session_id)["host_instance_id"],
                         "inst-a")
        self.assertEqual(self.row(first.session_id)["host_session_id"],
                         first.session_id)
        child = self.bind(lane="s1/lane", title=">> s1/lane",
                          scope="s1/lane/c", parent_sid=first.session_id,
                          parent_name="s1/lane")
        self.assertEqual(child.title, ">> s1/lane")
        self.fake.lose_create_reply = True
        self.fake.delay_listings = 0
        lost = self.bind(lane="s1/other", title="s1/other", scope="s1/other")
        self.assertTrue(lost.reconciled)
        self.assertEqual(len([one for one in self.fake.sessions.values()
                              if one["title"] == "s1/other"]), 1)
        before = len(self.fake.requests)
        self.reader.instance = an_instance(instance_id="inst-z", token="tok-z")
        with self.assertRaises(session_host.SessionHostRefused):
            self.host.prompt(first.session_id, "go", "p-1")
        self.assertEqual(len(self.fake.requests), before)
        self.reader.instance = self.instance
        self.host.prompt(child.session_id, "go", "p-1")
        self.host.steer(child.session_id, "hurry", "p-2")
        self.assertEqual(
            [one["prompt_id"]
             for one in self.fake.running[child.session_id]["steers"]], ["p-2"])
        self.assertEqual(self.fake.running[first.session_id], None)
        self.assertEqual(session_host.ENDPOINTS, fake_host.SHAPES)
        changed = dict(fake_host.SHAPES)
        changed["prompt"] = ("POST", "/sessions/{sid}/prompts",
                             ("prompt_id", "text", "model"), ("prompt_id",))
        self.assertNotEqual(session_host.ENDPOINTS, changed)


class InstanceFiles(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="bvh-s7a-inst-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.pid = os.getpid()
        self.created = ifc.process_creation_time(self.pid)

    def publish(self, name="host.json", **over):
        data = {"instance_id": "inst-a", "pid": self.pid,
                "created_at": self.created, "port": 7101,
                "version": "2.10.1", "token": "tok-one",
                "started_at": "2026-12-24T00:00:00+00:00"}
        data.update(over)
        (self.root / name).write_text(json.dumps(data), encoding="utf-8")

    def test_an_unreadable_file_is_retried_once_and_then_refused(self):
        (self.root / "host.json").write_text("{not json", encoding="utf-8")
        retries = []
        reader = host_instances.HostInstances(
            self.root, retry=lambda: retries.append(1))
        with self.assertRaises(host_instances.HostRefused) as caught:
            reader.read()
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        self.assertEqual(retries, [1], "the read was not retried exactly once")

    def test_the_retry_reads_the_file_again(self):
        (self.root / "host.json").write_text("{not json", encoding="utf-8")
        reader = host_instances.HostInstances(self.root,
                                              retry=lambda: self.publish())
        self.assertEqual(reader.read().instance_id, "inst-a")

    def test_an_empty_directory_is_no_instance_and_a_dead_pid_is_unreachable(
            self):
        reader = host_instances.HostInstances(self.root, retry=lambda: None)
        with self.assertRaises(host_instances.HostRefused) as caught:
            reader.read()
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)
        self.publish(created_at="1")
        with self.assertRaises(host_instances.HostRefused) as caught:
            reader.read()
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_two_live_instances_are_refused_and_one_dead_one_is_skipped(self):
        reader = host_instances.HostInstances(self.root, retry=lambda: None)
        self.publish("a.json")
        self.publish("b.json", instance_id="inst-b", port=7102)
        with self.assertRaises(host_instances.HostRefused) as caught:
            reader.read()
        self.assertEqual(caught.exception.code, ifc.CHECK_REFUSED)
        (self.root / "b.json").write_text(json.dumps(
            {"instance_id": "inst-b", "pid": self.pid, "created_at": "1",
             "port": 7102}), encoding="utf-8")
        self.assertEqual(reader.read().instance_id, "inst-a")
        self.assertEqual(reader.find("inst-b").port, 7102)
