#!/usr/bin/env python3
"""The lease past its own end, and the words a stuck row is read by (S3-O64, r30).

`lanes/s1/mission-flake.txt`: a page written by a killed tick stayed WRITTEN, its
one result OUTCOME_UNKNOWN; four ticks inside the lease named it `lease_held`,
and two ticks whose clock was moved past the lease's own end returned 0 and
settled nothing. The reading kept no reason for those two ticks, so the cause
was a guess. The first two nodes here pin the rule that must not move; the
third pins that a sweep's refusal now names the store's own code and the pid it
read, so the next occurrence names itself.

The rule (frozen): `core/contract_suite.py` 505-508 and `interfaces.py` 19, 173
-- a lease with an unreadable child is **never** reclaimed, and unreadable means
held. An error never frees a lock. So both answers a runner can give about the
killed tick's pid -- alive, or unreadable -- keep the repo, and only a proved
death frees it.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot"),
              str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import selftest_gate  # noqa: E402
import state_schema as schema  # noqa: E402

PUBLIC = "example/repo"
TICKET = "PROJ-7"
LANE = "s3/o64"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


def _iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def scene(state="INTEGRATE", **extra):
    body = {"bot": "agent", "key": TICKET, "state": state, "revision": 3,
            "comments": []}
    body.update(extra)
    return body


class _World:
    """One store, one remote-write lease taken by "a killed tick", one clock."""

    def __init__(self, test, scene_body=None):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-o64-lease-"))
        self.conn = schema.open_control(self.directory / "control.db", create=True)
        schema.set_incidents_source(self.conn, "control.db")
        self.conn.commit()
        self.now = time.time()
        self.store = leases_module.LeaseStore(
            self.directory / "control.db", clock=lambda: _iso(self.now))
        self.ident = ifc.ProcessIdentity.current()
        self.lease = self.store.acquire_remote_write(
            PUBLIC, "killed/%s/%s/x" % (self.ident.pid, self.ident.created_at),
            [self.ident], 60)
        saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        try:
            self.gate = outbound_gate.OutboundGate(
                conn=self.conn, lane=LANE, policy=POLICY)
            self.adapter = self.gate.gated_tracker(
                jira_adapter.JiraTrackerAdapter(
                    transport=jira_adapter.SceneTransport(
                        scene_body or scene())))
        finally:
            if saved is None:
                os.environ.pop(selftest_gate.ENV, None)
            else:
                os.environ[selftest_gate.ENV] = saved
        test.addCleanup(self.close)

    def past_the_end(self, seconds=61):
        self.now += seconds
        return self.now

    def writer(self):
        return remote_writes.RemoteWriter(
            self.directory / "control.db", lane=LANE, policy=POLICY,
            repo=PUBLIC, settle_seconds=120, clock=lambda: self.now,
            lease_store=self.store)

    def close(self):
        try:
            self.conn.close()
        except Exception:                      # noqa: BLE001 - closing anyway
            pass
        import shutil
        shutil.rmtree(str(self.directory), ignore_errors=True)


class TheLeasePastItsEnd(unittest.TestCase):
    """`holding()` on a lease whose own end has passed: only death frees it."""

    def answer(self, value):
        """The platform's answer to "can this pid be observed?".

        `_running` is the one call that asks it; `None` is "not observable" (a
        pid the caller may not open), never "no such process".
        """
        saved = leases_module._running
        leases_module._running = lambda pid: value
        self.addCleanup(setattr, leases_module, "_running", saved)

    def refused(self, world, value):
        world.past_the_end()
        self.answer(value)
        writer = world.writer()
        self.addCleanup(writer.close)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            with writer.holding():
                self.fail("an owner that is not proved dead gave up the repo")
        return caught.exception

    def test_a_living_owner_past_the_end_still_holds_the_repo(self):
        world = _World(self)
        exc = self.refused(world, True)
        self.assertEqual(exc.code, ifc.LEASE_HELD)
        self.assertIn("lease_child_alive", str(exc.detail))
        self.assertIn(str(world.ident.pid), str(exc.detail))

    def test_an_unreadable_owner_past_the_end_is_still_held_by_its_own_code(self):
        """Unreadable means held (contract_suite 505-508, interfaces 19/173)."""
        world = _World(self)
        exc = self.refused(world, None)
        self.assertEqual(exc.code, ifc.LEASE_HELD)
        self.assertIn("lease_child_unreadable", str(exc.detail))
        self.assertIn(str(world.ident.pid), str(exc.detail))


class TheSweepNamesItsRefusal(unittest.TestCase):
    """A row the sweep cannot settle says why: the store's code, and the pid."""

    def answer(self, value):
        saved = leases_module._running
        leases_module._running = lambda pid: value
        self.addCleanup(setattr, leases_module, "_running", saved)

    def test_the_reason_carries_the_code_and_the_pid(self):
        world = _World(self)
        writer = world.writer()
        self.addCleanup(writer.close)
        key = "bvh:page:o64-reason"
        body = jira_adapter.comment_body(TICKET, "an invented page")
        intent, _mode, _result = writer.begin(
            world.adapter, "page", TICKET, body=body, key=key,
            ticket_key=TICKET)
        self.assertTrue(intent.intent_id, intent)
        # another owner's lease, past its end, on a pid the probe cannot observe
        world.past_the_end()
        self.answer(None)
        outcomes = writer.reconcile(world.adapter)
        self.assertTrue(outcomes, "the sweep read no intent")
        why = str(outcomes[0].why or "")
        self.assertIn("lease_held", why)
        self.assertIn("lease_child_unreadable", why,
                      "the store's own code is dropped on the way: %r" % (why,))
        self.assertIn(str(world.ident.pid), why,
                      "the pid the death test read is dropped: %r" % (why,))


if __name__ == "__main__":
    unittest.main()
