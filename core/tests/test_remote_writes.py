#!/usr/bin/env python3
"""P03: remote writes on control.db — one holder, one attempt, one lookup.

The writer, the lease store and the gate are the repository's real ones; the
remote is a file-backed adapter, because no test writes to a real service.
Every case of the rules A-I has a test here, with real processes where a
process matters.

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
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
LANE = "s1/p03"
REPO = "example/repo"


class LocalRemote:
    """A file-backed stand-in for a tracker: objects, their keys, their bodies."""

    def __init__(self, path, *, silent=False, alter=False, listing=None,
                 repo=REPO):
        self.path = Path(path)
        self.repo = repo
        self.silent = silent
        self.alter = alter
        self.listing = listing
        self.calls = []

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

    def comment(self, key, body, intent_key):
        self.calls.append(("comment", key, body, intent_key))
        if not self.silent:
            objects = self._load()
            remote_id = "C-" + uuid.uuid4().hex[:8]
            objects[remote_id] = {"remote_id": remote_id, "key": intent_key,
                                  "ticket": key,
                                  "body": "TRUNCATED" if self.alter else body,
                                  "kind": "comment"}
            self._save(objects)
        return ifc.Delivery("written", key=intent_key, remote_id="C-1",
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
        if self.listing is not None:
            return self.listing(key)
        return [ifc.Comment(comment_id=remote_id, author_id="lane", at="t",
                            body=entry.get("body"), key=entry.get("key"))
                for remote_id, entry in self._load().items()
                if entry.get("ticket") == key and entry.get("kind") == "comment"]

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=0)

    def list_ready(self, query):
        return []

    def transition(self, key, state, source_id, intent_key):
        return ifc.Delivery("written", key=intent_key, remote_id="T-1")

    def publish_plan(self, key, plan, expected_version, intent_key):
        return ifc.Delivery("written", key=intent_key, remote_id="P-1")

    def read_plan(self, key):
        return ifc.PlanView(locator="comment:1", digest="d", version="v1")

    def validate_delivery(self, key, expected):
        return expected


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = float(now)
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += float(seconds)


class Project:
    def __init__(self, root, *, clock=None, settle_seconds=0, repo=REPO,
                 bot_account=None, processes=None):
        self.root = Path(root)
        self.db = self.root / "control.db"
        self.remote_path = self.root / "remote.json"
        self.clock = clock or Clock()
        self.conn = schema.open_control(self.db, create=True)
        source = self.root / "incidents.json"
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": []}), encoding="utf-8")
        incidents_migrate.import_json(self.conn)
        self.remote = LocalRemote(self.remote_path)
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                               policy=POLICY)
        self.adapter = self.gate.gated_tracker(self.remote)
        self.leases = leases_module.LeaseStore(self.db)
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=LANE, policy=POLICY, repo=repo,
            bot_account=bot_account, settle_seconds=settle_seconds,
            clock=self.clock, sleep=self.clock.sleep, lease_store=self.leases,
            processes=processes)

    def close(self):
        for handle in (self.writer, self.leases, self.conn):
            try:
                handle.close()
            except Exception:
                pass


class _Base(unittest.TestCase):
    settle_seconds = 120

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-rw-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = Project(self.tmp,
                               settle_seconds=self.settle_seconds)
        self.addCleanup(self.project.close)

    def write(self, writer=None, adapter=None, key=None, body="a note",
              kind="comment", target="PROJ-1", **options):
        writer = writer or self.project.writer
        adapter = adapter or self.project.adapter

        def call(gated, intent_key):
            return gated.comment(target, remote_writes.body_with_key(
                body, intent_key), intent_key)

        return writer.send(adapter, call, kind=kind, target=target, body=body,
                           key=key, **options)


class OneHolderTest(_Base):
    """A: one holder, taken before any row and released after the call."""

    def test_an_ordinary_write_takes_and_releases_the_lease(self):
        outcome = self.write()
        self.assertEqual(outcome.intent.state, "CONFIRMED")
        self.assertEqual(len(self.project.remote.objects()), 1)
        self.assertEqual(self.project.leases.held(scope=REPO), [])

    def test_a_busy_repo_is_refused_and_leaves_no_row(self):
        self.project.leases.acquire_remote_write(REPO, "someone-else",
                                                 (ifc.ProcessIdentity.current(),),
                                                 60)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write()
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
        self.assertEqual(self.project.writer.intents(), [])
        self.assertEqual(self.project.remote.objects(), {})

    def test_an_expired_own_lease_is_taken_anew(self):
        clock = Clock()
        project = Project(self.tmp / "expired", clock=clock)
        self.addCleanup(project.close)
        project.leases.acquire_remote_write(
            REPO, project.writer.owner_id, (ifc.ProcessIdentity.current(),), 5)
        clock.now += 10
        outcome = self.write(writer=project.writer, adapter=project.adapter)
        self.assertEqual(outcome.intent.state, "CONFIRMED")

    def test_a_writer_with_no_process_is_refused(self):
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            Project(self.tmp / "noproc", processes=())
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_writer_bound_to_another_repo_is_refused(self):
        other = remote_writes.RemoteWriter(self.project.db, lane=LANE,
                                           policy=POLICY, repo="other/thing",
                                           clock=self.project.clock,
                                           sleep=self.project.clock.sleep)
        self.addCleanup(other.close)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write(writer=other, key="bvh:other1")
        self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)
        self.assertEqual(other.intents(), [])


class OneAttemptTest(_Base):
    """B: one attempt at a time, marked in doubt before the call."""

    def test_the_attempt_is_marked_before_the_call(self):
        intent, mode, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key="bvh:att1",
            body="a note")
        self.assertEqual(mode, "new")
        with self.project.writer.holding():
            claimed = self.project.writer.claim(intent)
        result = self.project.writer.result(claimed.intent_id)
        self.assertEqual(result.outcome, "OUTCOME_UNKNOWN")
        self.assertTrue(result.written_at)
        self.assertEqual(self.project.writer.intent(claimed.intent_id).state,
                         "WRITTEN")

    def test_two_takers_leave_one_attempt(self):
        key = "bvh:two"
        intent, mode, _ = self.project.writer.begin(self.project.adapter,
                                                    "comment", "PROJ-1",
                                                    key=key, body="a note")
        self.assertEqual(mode, "new")
        with self.project.writer.holding():
            claimed = self.project.writer.claim(intent)
            self.assertEqual(claimed.state, "WRITTEN")
            with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
                self.project.writer.claim(self.project.writer.intent(
                    intent.intent_id))
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
        self.assertEqual(self.project.writer.result(intent.intent_id).outcome,
                         "OUTCOME_UNKNOWN")


class OnlyALookupTest(_Base):
    """C: after the call, and in reconcile, only a lookup decides."""

    def test_found_once_with_the_same_content_is_landed_and_confirmed(self):
        outcome = self.write()
        self.assertEqual(outcome.result.outcome, "LANDED")
        self.assertEqual(outcome.intent.state, "CONFIRMED")

    def test_other_content_at_the_remote_stays_in_doubt(self):
        altered = LocalRemote(self.project.remote_path, alter=True)
        outcome = self.write(adapter=self.project.gate.gated_tracker(altered))
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("not this write", outcome.why)
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_two_objects_with_one_key_stay_in_doubt_as_a_duplicate(self):
        key = "bvh:dup"
        self.project.writer.begin(self.project.adapter, "comment", "PROJ-1",
                                  key=key, body="a note")
        for _ in (1, 2):
            self.project.remote.comment("PROJ-1", "a note\n" + key, key)
        outcomes = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(len(outcomes), 1)
        self.assertIn("duplicate", outcomes[0].why)
        self.assertEqual(outcomes[0].intent.state, "OUTCOME_UNKNOWN")
        self.assertEqual(len(self.project.remote.objects()), 2)

    def test_a_lookup_that_fails_in_any_way_leaves_doubt(self):
        class Broken(LocalRemote):
            def lookup_by_key(self, intent_key):
                raise ConnectionError("the network went away")

        adapter = self.project.gate.gated_tracker(Broken(
            self.project.remote_path))
        outcome = self.write(adapter=adapter)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("in doubt", outcome.why)


    def test_a_claim_without_a_lease_is_refused(self):
        intent, mode, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key="bvh:nolease",
            body="a note")
        self.assertEqual(mode, "new")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.claim(intent)
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_HELD)
        self.assertEqual(self.project.writer.intent(intent.intent_id).state,
                         "INTENDED")

    def test_a_claim_under_another_owner_is_refused(self):
        self.project.leases.acquire_remote_write(
            REPO, "someone-else", (ifc.ProcessIdentity.current(),), 60)
        intent, _, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key="bvh:other2",
            body="a note")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.claim(intent)
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)

    def test_reconcile_refuses_a_raw_adapter(self):
        intent, _, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key="bvh:rawrec",
            body="a note")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.reconcile(self.project.remote)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(self.project.writer.intent(intent.intent_id).state,
                         "INTENDED")

    def test_a_failed_lookup_does_not_stop_the_sweep(self):
        first = self.project.writer.begin(self.project.adapter, "comment",
                                          "PROJ-1", key="bvh:s1", body="q")
        second = self.project.writer.begin(self.project.adapter, "comment",
                                           "PROJ-1", key="bvh:s2", body="q")
        self.project.remote.comment("PROJ-1", "q\nbvh:s2", "bvh:s2")

        class OneBroken(LocalRemote):
            def lookup_by_key(self, intent_key):
                if intent_key == "bvh:s1":
                    raise RuntimeError("one bad key")
                return super().lookup_by_key(intent_key)

        outcomes = self.project.writer.reconcile(
            self.project.gate.gated_tracker(OneBroken(self.project.remote_path)))
        by_key = {outcome.intent.key: outcome for outcome in outcomes}
        self.assertEqual(by_key["bvh:s1"].intent.state, "OUTCOME_UNKNOWN")
        self.assertEqual(by_key["bvh:s2"].intent.state, "CONFIRMED")

    def test_not_found_is_not_not_written_until_the_settle_rule(self):
        clock = Clock()
        project = Project(self.tmp / "settle", clock=clock, settle_seconds=120)
        self.addCleanup(project.close)
        silent = LocalRemote(project.remote_path, silent=True)
        adapter = project.gate.gated_tracker(silent)
        outcome = self.write(writer=project.writer, adapter=adapter)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("younger", outcome.why)
        clock.now += 130
        outcomes = project.writer.reconcile(adapter)
        self.assertEqual(outcomes[0].result.outcome, "NOT_FOUND")
        self.assertEqual(clock.slept, [10])
        self.assertEqual(outcomes[0].intent.state, "WRITTEN")


class RepeatOnlyAfterNotFoundTest(_Base):
    """D: a repeat starts only from NOT_FOUND, through the claim again."""

    def test_a_doubted_write_is_not_sent_again_until_it_is_not_found(self):
        silent = LocalRemote(self.project.remote_path, silent=True)
        adapter = self.project.gate.gated_tracker(silent)
        key = "bvh:rep1"
        first = self.write(adapter=adapter, key=key)
        self.assertEqual(first.intent.state, "OUTCOME_UNKNOWN")
        second = self.write(adapter=self.project.adapter, key=key)
        self.assertFalse(second.sent)
        self.assertEqual(len(self.project.remote.objects()), 0)
        self.project.clock.now += 130          # past the settle window
        self.project.writer.reconcile(adapter)
        third = self.write(adapter=self.project.adapter, key=key)
        self.assertTrue(third.sent)
        self.assertEqual(third.intent.state, "CONFIRMED")
        self.assertEqual(len(self.project.remote.objects()), 1)


class GateRefusalTest(_Base):
    """E: a gate refusal proves nothing left; every other error is doubt."""

    def test_a_gate_refusal_withdraws_the_attempt_and_a_retry_needs_no_reconcile(self):
        bad_policy = outbound_gate.OutboundGate(
            conn=self.project.conn, lane=LANE,
            policy={"scan": "nonsense"}).gated_tracker(self.project.remote)
        key = "bvh:gate1"
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write(adapter=bad_policy, key=key)
        self.assertEqual(caught.exception.code, "policy_refused")
        intent = self.project.writer.intent_by_key(key)
        self.assertEqual(intent.state, "INTENDED")
        self.assertIsNone(self.project.writer.result(intent.intent_id))
        retry = self.write(key=key)
        self.assertTrue(retry.sent)
        self.assertEqual(retry.intent.state, "CONFIRMED")

    def test_an_adapter_unknown_after_the_call_is_doubt_not_abandoned(self):
        events = []

        def call(gated, intent_key):
            events.append("entered")
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN, "host gone")

        outcome = self.project.writer.send(self.project.adapter, call,
                                           kind="comment", target="PROJ-1",
                                           body="a note", settle_seconds=120)
        self.assertEqual(events, ["entered"])
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertNotEqual(outcome.intent.state, "ABANDONED")


class SameKeyTest(_Base):
    """F: the same key with another write is refused; the same one returns."""

    def test_another_content_under_a_confirmed_key_is_refused(self):
        self.write(key="bvh:c1", body="one")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write(key="bvh:c1", body="two")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_another_target_or_kind_under_a_key_is_refused(self):
        self.write(key="bvh:c2", body="one")
        with self.assertRaises(remote_writes.RemoteWriteRefused):
            self.write(key="bvh:c2", body="one", target="PROJ-9")
        with self.assertRaises(remote_writes.RemoteWriteRefused):
            self.write(key="bvh:c2", body="one", kind="plan_publish")

    def test_the_same_write_returns_the_stored_result(self):
        first = self.write(key="bvh:c3", body="one")
        again = self.write(key="bvh:c3", body="one")
        self.assertFalse(again.sent)
        self.assertEqual(again.intent.state, "CONFIRMED")
        self.assertEqual(again.result.outcome, "LANDED")
        self.assertEqual(again.result.remote_id, first.result.remote_id)
        self.assertEqual(len(self.project.remote.objects()), 1)


class IntendedFoundTest(_Base):
    """G: an INTENDED intent whose object is at the remote is settled."""

    def test_an_intended_intent_is_settled_not_refused(self):
        intent, mode, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key="bvh:g1",
            body="a note")
        self.assertEqual(mode, "new")
        self.project.remote.comment(
            "PROJ-1", remote_writes.body_with_key("a note", "bvh:g1"), "bvh:g1")
        outcomes = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(outcomes[0].intent.state, "CONFIRMED")
        self.assertEqual(outcomes[0].result.outcome, "LANDED")


class SuccessAfterCommitTest(_Base):
    """H: success only after COMMIT; confirm reads the stored row."""

    def test_confirm_refuses_without_a_stored_landed_result(self):
        intent, _, _ = self.project.writer.begin(self.project.adapter,
                                                 "comment", "PROJ-1",
                                                 body="a note")
        with self.project.writer.holding():
            claimed = self.project.writer.claim(intent)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.confirm(claimed)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertEqual(self.project.writer.intent(intent.intent_id).state,
                         "WRITTEN")

    def test_a_failed_commit_is_a_refusal_not_a_success(self):
        real = self.project.writer._conn

        class NoCommit:
            def __init__(self, handle):
                object.__setattr__(self, "_handle", handle)

            def execute(self, sql, *args):
                if str(sql).strip().upper().startswith("COMMIT"):
                    raise sqlite3.OperationalError("disk I/O error")
                return object.__getattribute__(self, "_handle").execute(sql, *args)

            def __getattr__(self, name):
                return getattr(object.__getattribute__(self, "_handle"), name)

        self.project.writer._conn = NoCommit(real)
        try:
            with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
                self.project.writer.begin(self.project.adapter, "comment",
                                          "PROJ-1", body="a note")
        finally:
            self.project.writer._conn = real
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertEqual(self.project.writer.intents(), [])


class Drift(_Base):
    """I: what is at the remote and not accounted for."""

    def test_an_unattributed_write_is_flagged(self):
        honest = self.write()
        raw_key = "bvh:rw-" + uuid.uuid4().hex[:12]
        self.project.remote.comment("PROJ-1", "raw tool\n" + raw_key, raw_key)
        findings = self.project.writer.drift(self.project.adapter, "PROJ-1")
        keys = [found.key for found in findings]
        self.assertIn(raw_key, keys)
        self.assertNotIn(honest.intent.key, keys)
        kinds = {found.kind for found in findings if found.key == raw_key}
        self.assertEqual(kinds, {"comment:no-intent"})

    def test_two_objects_with_one_key_are_reported(self):
        key = "bvh:dd"
        self.project.writer.begin(self.project.adapter, "comment", "PROJ-1",
                                  key=key, body="a note")
        for _ in (1, 2):
            self.project.remote.comment("PROJ-1", "a note\n" + key, key)
        kinds = [found.kind for found in
                 self.project.writer.drift(self.project.adapter, "PROJ-1")]
        self.assertIn("comment:duplicate", kinds)

    def test_a_keyless_persons_comment_is_ordinary_and_the_bots_is_drift(self):
        bot = Project(self.tmp / "bot", bot_account="harness-bot")
        self.addCleanup(bot.close)
        bot.remote.comment = None
        objects = {"C-1": {"remote_id": "C-1", "key": None, "ticket": "PROJ-1",
                           "body": "a question", "kind": "comment"},
                   "C-2": {"remote_id": "C-2", "key": None, "ticket": "PROJ-1",
                           "body": "from the bot", "kind": "comment"}}
        path = bot.remote_path
        path.write_text(json.dumps(objects), encoding="utf-8")

        class Authors(LocalRemote):
            def read_comments(self, key):
                return [ifc.Comment(comment_id="C-1", author_id="a person",
                                    at="t", body="a question", key=None),
                        ifc.Comment(comment_id="C-2",
                                    author_id="harness-bot", at="t",
                                    body="from the bot", key=None)]

        findings = bot.writer.drift(bot.gate.gated_tracker(
            Authors(path)), "PROJ-1")
        self.assertEqual([(found.remote_id, found.kind) for found in findings],
                         [("C-2", "comment:no-key")])

    def test_a_failed_listing_is_not_checked_and_never_clean(self):
        class NoList(LocalRemote):
            def read_comments(self, key):
                raise ConnectionError("listing failed")

        findings = self.project.writer.drift(
            self.project.gate.gated_tracker(NoList(self.project.remote_path)),
            "PROJ-1")
        self.assertEqual([found.kind for found in findings],
                         ["listing:not-checked"])

    def test_an_adapter_that_cannot_list_is_not_checked(self):
        host = adapter_doubles.StrictCodeHost()
        gated = self.project.gate.gated_code_host(host)
        shape = [found.kind for found in self.project.writer.drift(gated,
                                                                  "integration/s1")]
        self.assertIn("listing:not-checked", shape)


class Crash(_Base):
    """A kill, at every point, leaves one object and one completed row."""

    CHILD = r"""
import os, sys
root, db, remote_path, key, kill_at, now = (sys.argv[1], sys.argv[2],
                                            sys.argv[3], sys.argv[4],
                                            int(sys.argv[5]), float(sys.argv[6]))
sys.path[:0] = [root + "/core", root + "/core/tests"]
import interfaces as ifc
import lease_store as leases_module
import outbound_gate
import remote_writes
import state_schema
import test_remote_writes as helpers
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
state = state_schema.open_control(db)
gate = outbound_gate.OutboundGate(conn=state, lane="s1/p03", policy=POLICY)
remote = helpers.LocalRemote(remote_path)
adapter = gate.gated_tracker(remote)
leases = leases_module.LeaseStore(db)
writer = remote_writes.RemoteWriter(db, lane="s1/p03", policy=POLICY,
                                    repo="example/repo", settle_seconds=0,
                                    clock=lambda: now, sleep=lambda s: None,
                                    lease_store=leases)
def call(gated, intent_key):
    return gated.comment("PROJ-1", remote_writes.body_with_key("a note",
                                                              intent_key),
                         intent_key)
if kill_at == 0:
    os._exit(9)
intent, mode, _ = writer.begin(adapter, "comment", "PROJ-1", key=key,
                               body="a note")
if kill_at == 1:
    os._exit(9)
with writer.holding():
    intent = writer.claim(intent)
    if kill_at == 2:
        os._exit(9)
    try:
        call(adapter, intent.key)
    except Exception:
        pass
    if kill_at == 3:
        os._exit(9)
    writer.settle(adapter, intent)
    if kill_at == 4:
        os._exit(9)
print(intent.key)
"""

    def child(self, kill_at, key):
        return subprocess.Popen(
            [sys.executable, "-B", "-c", self.CHILD, str(ROOT),
             str(self.project.db), str(self.project.remote_path), key,
             str(kill_at), repr(self.project.clock.now)], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)

    def test_one_remote_object_and_one_completed_row(self):
        points = {0: "before the intent", 1: "after the intent",
                  2: "after the claim", 3: "after the call",
                  4: "after the settle"}
        for kill_at, label in points.items():
            with self.subTest(kill_at=kill_at, at=label):
                self.project.close()
                case = Path(tempfile.mkdtemp(dir=self.tmp, prefix="case-"))
                self.project = Project(case)
                key = "bvh:rw-" + uuid.uuid4().hex[:12]
                child = self.child(kill_at, key)
                child.communicate(timeout=120)
                settled = self.project.writer.reconcile(self.project.adapter)
                intents = self.project.writer.intents()
                objects = self.project.remote.objects()
                if kill_at in (0, 1, 2):
                    self.assertLessEqual(len(intents), 1)
                    if intents:
                        self.assertIn(intents[0].state,
                                      ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN"))
                        self.assertEqual(objects, {})
                    self.project.clock.now += 130      # past the settle window
                    self.project.writer.reconcile(self.project.adapter)
                    retry = self.write(key=key)
                    self.assertEqual(retry.intent.state, "CONFIRMED")
                else:
                    self.assertEqual(len(intents), 1)
                    self.assertEqual(len(objects), 1, label)
                    self.assertEqual(intents[0].state, "CONFIRMED")
                    self.assertEqual(self.project.writer.result(
                        intents[0].intent_id).outcome, "LANDED")
                    for outcome in settled:
                        self.assertEqual(outcome.intent.state, "CONFIRMED")
                self.assertEqual(len(self.project.remote.objects()), 1)

    def test_two_processes_racing_one_key_leave_one_object(self):
        key = "bvh:rw-" + uuid.uuid4().hex[:12]
        children = [self.child(9, key) for _ in range(2)]
        for child in children:
            child.communicate(timeout=120)
        self.assertEqual(len(self.project.remote.objects()), 1)
        self.assertEqual(len(self.project.writer.intents()), 1)
        self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(self.project.writer.intents()[0].state, "CONFIRMED")


class ContractTest(_Base):
    """The adapter surface this path drives, in the frozen suite, zero skips."""

    def run_leg(self, interface, double, kind):
        project = Project(Path(tempfile.mkdtemp(dir=self.tmp)))

        def factory():
            inner = double()
            gate = outbound_gate.OutboundGate(conn=project.conn, lane=LANE,
                                              policy=POLICY)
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


if __name__ == "__main__":
    unittest.main()
