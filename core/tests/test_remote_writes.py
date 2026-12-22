#!/usr/bin/env python3
"""P03: remote writes on control.db — the intent, the key, the result, reconcile.

The writer, the lease store and the gate are the repository's real ones; the
*remote* is a file-backed adapter, because no test writes to a real service.
Everything the crash cases need is on disk: the intent and result rows in
`control.db`, the object in the adapter's file, and the process that dies.

Synthetic keys are assembled at run time, so no provider-shaped string is in
the tree.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests"))

import adapter_doubles  # noqa: E402
import contract_suite  # noqa: E402
import incidents_migrate  # noqa: E402
import incidents_store  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
FAIL_CLOSED = POLICY
LANE = "s1/p03"


class LocalRemote:
    """A file-backed stand-in for a tracker: objects, their keys, their bodies.

    Test code only: S-PLN and S5 own the real adapters. It is a separate object
    so a process can die in the middle of a write and the object stays on disk.
    """

    def __init__(self, path, *, fail_after_write=False, silent=False):
        self.path = Path(path)
        self.fail_after_write = fail_after_write
        self.silent = silent
        self.calls = []

    # -- the object store ---------------------------------------------------
    def _load(self):
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, objects):
        temporary = self.path.with_name(self.path.name + ".tmp-" +
                                        uuid.uuid4().hex[:6])
        temporary.write_text(json.dumps(objects, sort_keys=True),
                             encoding="utf-8")
        os.replace(str(temporary), str(self.path))

    def objects(self):
        return self._load()

    # -- TrackerAdapter -----------------------------------------------------
    def comment(self, key, body, intent_key):
        self.calls.append(("comment", key, body, intent_key))
        if not self.silent:
            objects = self._load()
            remote_id = "C-" + uuid.uuid4().hex[:8]
            objects[remote_id] = {"remote_id": remote_id, "key": intent_key,
                                  "ticket": key, "body": body,
                                  "kind": "comment"}
            self._save(objects)
        if self.fail_after_write:
            raise RuntimeError("the reply was lost on the way back")
        return ifc.Delivery("written", key=intent_key, remote_id="C-lost",
                            read_back=body)

    def lookup_by_key(self, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        for remote_id, entry in self._load().items():
            if entry.get("key") == intent_key:
                return ifc.Found(key=intent_key, remote_id=remote_id,
                                 kind=entry.get("kind", "comment"),
                                 body_hash=remote_writes.body_hash(
                                     entry.get("body", "")))
        raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING,
                                   f"no object carries {intent_key}")

    def read_comments(self, key):
        return [ifc.Comment(comment_id=remote_id, author_id="lane",
                            at="t", body=entry.get("body"),
                            key=entry.get("key"))
                for remote_id, entry in self._load().items()
                if entry.get("ticket") == key and entry.get("kind") == "comment"]

    def read_ticket(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ARGUMENT_MISSING)
        return ifc.TicketView(key=key, state="CODING", revision=0)

    def list_ready(self, query):
        return []

    def transition(self, key, state, source_id, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.INTENT_KEY_REQUIRED)
        return ifc.Delivery("written", key=intent_key, remote_id="T-1")

    def publish_plan(self, key, plan, expected_version, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.INTENT_KEY_REQUIRED)
        return ifc.Delivery("written", key=intent_key, remote_id="P-1")

    def read_plan(self, key):
        return ifc.PlanView(locator="comment:1", digest="d", version="v1")

    def validate_delivery(self, key, expected):
        return expected


class Project:
    """A control.db with a migrated incident store, a remote and a lease store."""

    def __init__(self, root):
        self.root = Path(root)
        self.db = self.root / "control.db"
        self.remote_path = self.root / "remote.json"
        self.conn = schema.open_control(self.db, create=True)
        source = self.root / "incidents.json"
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": []}), encoding="utf-8")
        incidents_migrate.import_json(self.conn)
        self.remote = LocalRemote(self.remote_path)
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                               policy=FAIL_CLOSED)
        self.adapter = self.gate.gated_tracker(self.remote)
        self.leases = leases_module.LeaseStore(self.db)
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=LANE, policy=FAIL_CLOSED, lease_store=self.leases)

    def close(self):
        try:
            self.writer.close()
        except Exception:
            pass
        try:
            self.leases.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-remote-writes-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = Project(self.tmp)
        self.addCleanup(self.project.close)

    def write(self, writer=None, adapter=None, key=None, body="a note",
              kind="comment", target="PROJ-1", repo="example/repo",
              ttl_seconds=60, **options):
        writer = writer or self.project.writer
        adapter = adapter or self.project.adapter

        def call(gated, intent_key):
            return gated.comment(target, remote_writes.body_with_key(
                body, intent_key), intent_key)

        return writer.send(adapter, call, kind=kind, target=target, repo=repo,
                           body=body, key=key, ttl_seconds=ttl_seconds,
                           **options)


class OrdinaryTest(_Base):
    def test_a_write_is_landed_confirmed_and_not_flagged(self):
        outcome = self.write()
        self.assertTrue(outcome.sent)
        self.assertEqual(outcome.intent.state, "CONFIRMED")
        self.assertEqual(outcome.result.outcome, "LANDED")
        self.assertEqual(len(self.project.remote.objects()), 1)
        self.assertEqual([found.key for found in self.project.writer.drift(
            self.project.adapter, "PROJ-1")], [])
        self.assertEqual(self.project.writer.pending(), [])

    def test_the_key_is_in_the_remote_object(self):
        outcome = self.write()
        objects = self.project.remote.objects()
        self.assertEqual(len(objects), 1)
        body = next(iter(objects.values()))["body"]
        self.assertTrue(body.rstrip().endswith(outcome.intent.key))
        self.assertEqual(next(iter(objects.values()))["key"], outcome.intent.key)

    def test_a_second_write_uses_a_second_key_and_a_second_object(self):
        first = self.write()
        second = self.write()
        self.assertNotEqual(first.intent.key, second.intent.key)
        self.assertEqual(len(self.project.remote.objects()), 2)
        self.assertEqual(len(self.project.writer.intents()), 2)


class HonestRefusalTest(_Base):
    def test_a_stub_that_reports_success_is_not_confirmed(self):
        stub = LocalRemote(self.project.remote_path, silent=True)
        adapter = self.project.gate.gated_tracker(stub)
        outcome = self.write(adapter=adapter)
        self.assertTrue(outcome.sent)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertNotEqual(outcome.intent.state, "CONFIRMED")
        self.assertEqual(self.project.remote.objects(), {})
        self.assertEqual([row.intent_id for row in
                          self.project.writer.pending()],
                         [outcome.intent.intent_id])

    def test_a_lost_reply_stays_in_doubt_and_is_found_by_key(self):
        lost = LocalRemote(self.project.remote_path, fail_after_write=True)
        adapter = self.project.gate.gated_tracker(lost)
        outcome = self.write(adapter=adapter)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertEqual(outcome.result.outcome, "OUTCOME_UNKNOWN")
        self.assertEqual(len(self.project.remote.objects()), 1)
        settled = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0].intent.state, "CONFIRMED")
        self.assertEqual(settled[0].result.outcome, "LANDED")
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_an_unknown_answer_is_not_read_as_not_written(self):
        class Unknown(LocalRemote):
            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the host could not be reached")

        adapter = self.project.gate.gated_tracker(
            Unknown(self.project.remote_path))
        outcome = self.write(adapter=adapter)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        settled = self.project.writer.reconcile(adapter)
        self.assertEqual(settled[0].intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("stays in doubt", settled[0].why)


class TwoWritersTest(_Base):
    def test_two_writers_with_one_intent_key_give_one_object(self):
        key = "bvh:rw-" + uuid.uuid4().hex[:12]
        other = remote_writes.RemoteWriter(
            self.project.db, lane=LANE, policy=FAIL_CLOSED,
            lease_store=self.project.leases)
        self.addCleanup(other.close)
        first = self.write(key=key)
        second = self.write(writer=other, key=key)
        self.assertTrue(first.sent)
        self.assertFalse(second.sent)
        self.assertIn("another writer holds this key", second.why)
        self.assertEqual(len(self.project.remote.objects()), 1)
        self.assertEqual(len(self.project.writer.intents()), 1)
        self.assertEqual(len(self.project.writer.results()), 1)

    def test_two_processes_racing_one_key_give_one_object(self):
        key = "bvh:rw-" + uuid.uuid4().hex[:12]
        children = [self.start_child(kill_at=99, key=key) for _ in range(2)]
        results = [child.communicate(timeout=60)[0] for child in children]
        self.assertEqual(len(results), 2)
        self.assertEqual(len(self.project.remote.objects()), 1)
        self.assertEqual(len(self.project.writer.intents()), 1)
        self.assertEqual(self.project.writer.intents()[0].state, "CONFIRMED")

    # -- the crash harness -------------------------------------------------
    CHILD = r"""
import json, os, sys
root, db, remote_path, kill_at, key, mode = (sys.argv[1], sys.argv[2],
                                             sys.argv[3], int(sys.argv[4]),
                                             sys.argv[5], sys.argv[6])
sys.path[:0] = [root + "/core", root + "/core/tests"]
import interfaces as ifc
import lease_store as leases_module
import outbound_gate
import remote_writes
import test_remote_writes as helpers
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
remote = helpers.LocalRemote(remote_path, fail_after_write=(mode == "lost"))
state = __import__("state_schema").open_control(db)
gate = outbound_gate.OutboundGate(conn=state, lane="s1/p03", policy=POLICY)
adapter = gate.gated_tracker(remote)
leases = leases_module.LeaseStore(db)
writer = remote_writes.RemoteWriter(db, lane="s1/p03", policy=POLICY,
                                    lease_store=leases)
if kill_at == 0:
    os._exit(9)
intent, claimed = writer.begin("comment", "PROJ-1", key=key, body="a note")
if not claimed:
    print("not-claimed")
    os._exit(0)
if kill_at == 1:
    os._exit(9)
writer.take_lease("example/repo", ttl_seconds=60)
writer.claim(intent, repo="example/repo")
if kill_at == 2:
    os._exit(9)
delivery = adapter.comment("PROJ-1",
                           remote_writes.body_with_key("a note", intent.key),
                           intent.key)
if kill_at == 3:
    os._exit(9)
written = writer.record(intent, outcome="LANDED", remote_id="C-x")
if kill_at == 4:
    os._exit(9)
writer.confirm(intent, written)
if kill_at == 5:
    os._exit(9)
print("done")
"""

    def start_child(self, kill_at, key, mode="ok"):
        return subprocess.Popen(
            [sys.executable, "-B", "-c", self.CHILD, str(ROOT), str(self.project.db),
             str(self.project.remote_path), str(kill_at), key, mode],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_one_remote_object_and_one_completed_row(self):
        points = {
            0: "before the intent",
            1: "after the intent, before the claim",
            2: "after the claim, before the remote call",
            3: "after the remote call, before the result",
            4: "after the result, before CONFIRMED",
            5: "after CONFIRMED",
        }
        for kill_at, label in points.items():
            with self.subTest(kill_at=kill_at, at=label):
                self.project.close()
                shutil.rmtree(self.tmp / "case", ignore_errors=True)
                case = Path(tempfile.mkdtemp(dir=self.tmp, prefix="case-"))
                self.project = Project(case)
                key = "bvh:rw-" + uuid.uuid4().hex[:12]
                child = self.start_child(kill_at, key)
                child.communicate(timeout=120)
                settled = self.project.writer.reconcile(self.project.adapter)
                intents = self.project.writer.intents()
                objects = self.project.remote.objects()
                if kill_at == 0:
                    self.assertEqual(intents, [])
                    self.assertEqual(objects, {})
                    # nothing was claimed, so the lane simply writes again
                    outcome = self.write(key=key)
                    self.assertEqual(outcome.intent.state, "CONFIRMED")
                    self.assertEqual(len(self.project.remote.objects()), 1)
                elif kill_at in (1, 2):
                    self.assertEqual(len(intents), 1)
                    self.assertEqual(objects, {})
                    self.assertEqual(settled[0].result.outcome, "NOT_FOUND")
                    # "not found = written again": the same key is written once
                    outcome = self.write(key=key)
                    self.assertTrue(outcome.sent)
                    self.assertEqual(outcome.intent.state, "CONFIRMED")
                    self.assertEqual(len(self.project.remote.objects()), 1)
                    self.assertEqual(len(self.project.writer.intents()), 1)
                else:
                    self.assertEqual(len(intents), 1)
                    self.assertEqual(len(objects), 1, label)
                    if kill_at == 5:
                        self.assertEqual(settled, [])
                        self.assertEqual(intents[0].state, "CONFIRMED")
                        self.assertEqual(
                            self.project.writer.result(
                                intents[0].intent_id).outcome, "LANDED")
                        self.assertEqual(len(self.project.writer.pending()), 0)
                        self.assertEqual(len(self.project.remote.objects()), 1)
                        continue
                    self.assertEqual(settled[0].intent.state, "CONFIRMED")
                    self.assertEqual(settled[0].result.outcome, "LANDED")
                    self.assertEqual(len(self.project.writer.results()), 1)
                    self.assertEqual(len(self.project.writer.pending()), 0)
                    self.assertEqual(len(self.project.remote.objects()), 1)


class LeaseTest(_Base):
    def test_a_write_without_a_live_lease_is_refused(self):
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write(take_lease=False)
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_HELD)
        self.assertEqual(self.project.remote.objects(), {})

    def test_a_lease_that_ended_before_the_claim_is_refused(self):
        self.project.leases.acquire_remote_write(
            "example/repo", self.project.writer.owner_id, (), 0)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write(take_lease=False)
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_HELD)
        self.assertEqual(self.project.remote.objects(), {})

    def test_a_lease_held_by_another_writer_is_refused(self):
        self.project.leases.acquire_remote_write("example/repo", "someone-else",
                                                 (), 60)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write(take_lease=False)
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
        self.assertEqual(self.project.remote.objects(), {})

    def test_a_lease_released_between_the_claim_and_the_call_is_refused(self):
        events = []

        def release_then_call(gated, intent_key):
            events.append("released")
            self.project.leases.release(
                self.project.leases.held(scope="example/repo")[0].lease_id,
                self.project.writer.owner_id, "released mid-write")
            return gated.comment("PROJ-1", "a note\n" + intent_key, intent_key)

        # the claim takes the lease, then the last look happens before the call:
        # this call runs after both, so the write is sent and the drift shows
        outcome = self.write()
        self.assertTrue(outcome.sent)
        self.assertTrue(self.project.leases.held(scope="example/repo"))
        # now the same sequence with the lease gone before the call
        key = "bvh:rw-" + uuid.uuid4().hex[:12]
        intent, claimed = self.project.writer.begin("comment", "PROJ-1",
                                                    key=key, body="a note")
        self.assertTrue(claimed)
        self.project.writer.claim(intent, repo="example/repo")
        self.project.leases.release(
            self.project.leases.held(scope="example/repo")[0].lease_id,
            self.project.writer.owner_id, "released before the call")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer._require_lease("example/repo", "send")
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_HELD)


class DriftTest(_Base):
    def test_an_unattributed_write_is_flagged(self):
        honest = self.write()
        raw_key = "bvh:rw-" + uuid.uuid4().hex[:12]
        self.project.remote.comment(
            "PROJ-1", "written by a raw tool\n" + raw_key, raw_key)
        findings = self.project.writer.drift(self.project.adapter, "PROJ-1")
        self.assertEqual([found.key for found in findings], [raw_key])
        self.assertEqual(findings[0].kind, "comment")
        self.assertIn("no intent row", findings[0].why)
        self.assertNotIn(honest.intent.key,
                         [found.key for found in findings])

    def test_a_key_that_belongs_to_an_intent_is_not_flagged(self):
        self.write()
        self.assertEqual(self.project.writer.drift(self.project.adapter,
                                                    "PROJ-1"), [])


class RefusalTest(_Base):
    def test_a_raw_adapter_is_refused(self):
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.send(
                self.project.remote,
                lambda gated, key: gated.comment("PROJ-1", "x\n" + key, key),
                kind="comment", target="PROJ-1", repo="example/repo")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(self.project.remote.calls, [])

    def test_a_key_that_is_not_a_bvh_key_is_refused(self):
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.begin("comment", "PROJ-1", key="rw-1",
                                      body="a note")
        self.assertEqual(caught.exception.code, ifc.INTENT_KEY_REQUIRED)

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.begin("frobnicate", "PROJ-1", body="a note")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_store_without_the_remote_tables_refuses(self):
        other = self.tmp / "other" / "control.db"
        other.parent.mkdir()
        conn = schema.open_control(other, create=True)
        conn.execute("DROP TABLE remote_write_results")
        conn.close()
        with self.assertRaises(Exception):
            remote_writes.RemoteWriter(other, lane=LANE, policy=FAIL_CLOSED)


class ContractTest(_Base):
    """The adapter surface this path drives, in the frozen suite, zero skips."""

    def gated(self, double):
        return self.project.gate.gated_code_host(double())

    def run_leg(self, interface, double, kind):
        project = Project(Path(tempfile.mkdtemp(dir=self.tmp)))

        def factory():
            inner = double()
            gate = outbound_gate.OutboundGate(conn=project.conn, lane=LANE,
                                              policy=FAIL_CLOSED)
            proxy = (gate.gated_code_host(inner) if kind == "CodeHost"
                     else gate.gated_tracker(inner))
            hook = getattr(inner, "contract_seed", None)
            if callable(hook):
                proxy.contract_seed = hook
            return proxy

        class Leg(unittest.TestCase):
            def runTest(this):
                contract_suite.check_interface(this, interface, impl=factory(),
                                               expect="implemented",
                                               factory=factory)

        result = unittest.TestResult()
        Leg().run(result)
        problems = [trace.strip().splitlines()[-1]
                    for _test, trace in result.failures + result.errors]
        self.assertEqual(problems, [], "\n".join(problems))
        self.assertEqual([reason for _test, reason in result.skipped], [],
                         "the suite skipped a call")
        project.close()

    def test_the_gated_code_host_meets_the_frozen_contract(self):
        self.run_leg("CodeHost", adapter_doubles.StrictCodeHost, "CodeHost")

    def test_the_gated_tracker_adapter_meets_the_frozen_contract(self):
        self.run_leg("TrackerAdapter", adapter_doubles.StrictTracker,
                     "TrackerAdapter")


class OrderTest(_Base):
    """The result is written before the intent is closed, and the lease before both."""

    def test_an_intent_without_a_landed_result_cannot_be_confirmed(self):
        intent, claimed = self.project.writer.begin("comment", "PROJ-1",
                                                    body="a note")
        self.assertTrue(claimed)
        self.project.writer.take_lease("example/repo", ttl_seconds=60)
        claimed_intent = self.project.writer.claim(intent, repo="example/repo")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.confirm(claimed_intent)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertEqual(self.project.writer.intent(intent.intent_id).state,
                         "WRITTEN")

    def test_a_claim_without_a_lease_is_refused(self):
        intent, claimed = self.project.writer.begin("comment", "PROJ-1",
                                                    body="a note")
        self.assertTrue(claimed)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.claim(intent, repo="example/repo")
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_HELD)
        self.assertEqual(self.project.writer.intent(intent.intent_id).state,
                         "INTENDED")



if __name__ == "__main__":
    unittest.main()
