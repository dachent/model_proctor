#!/usr/bin/env python3
"""P3 (S7a-A): the SessionHost adapter against a fake host (SES-1).

Invented ids, ports and tokens only; no test starts or stops a host and no test
reads the real instance directory. Every lease and row is in a temp store.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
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
            pages=self.pages.append, wait=self.waits.append)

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
