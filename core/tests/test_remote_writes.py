#!/usr/bin/env python3
"""P03 round 3: own lease, attempt marks, the kind table, drift.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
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


class Remote:
    """A file-backed stand-in for a tracker; the object is on disk."""

    def __init__(self, path, *, silent=False, alter=False, kind=None,
                 give_hash=True, listing=None, repo=REPO):
        self.path = Path(path)
        self.silent = silent
        self.alter = alter
        self.kind = kind
        self.give_hash = give_hash
        self.listing = listing
        self.repo = repo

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

    def comment(self, ticket, body, intent_key):
        if not self.silent:
            objects = self._load()
            remote_id = "C-" + uuid.uuid4().hex[:8]
            objects[remote_id] = {"remote_id": remote_id, "key": intent_key,
                                  "ticket": ticket,
                                  "body": "TRUNCATED" if self.alter else body,
                                  "kind": self.kind or "comment"}
            self._save(objects)
        return ifc.Delivery("written", key=intent_key, remote_id="C-1",
                            read_back=body)

    def lookup_by_key(self, intent_key):
        for remote_id, entry in self._load().items():
            if entry.get("key") == intent_key:
                return ifc.Found(
                    key=intent_key, remote_id=remote_id,
                    kind=entry.get("kind", "comment"),
                    body_hash=(remote_writes.body_hash(entry.get("body", ""))
                               if self.give_hash else None))
        raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING)

    def read_comments(self, ticket):
        if self.listing is not None:
            return self.listing(ticket)
        return [ifc.Comment(comment_id=remote_id, author_id="a person", at="t",
                            body=entry.get("body"), key=entry.get("key"))
                for remote_id, entry in self._load().items()
                if entry.get("ticket") == ticket]

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=0)

    def list_ready(self, query):
        return []

    def read_plan(self, key):
        return ifc.PlanView(locator="comment:1", digest="d", version="v1")

    def validate_delivery(self, key, expected):
        return expected


_TEMPLATE = []


def template_root():
    """One migrated store per process; a test copies it instead of building it."""
    if not _TEMPLATE:
        root = Path(tempfile.mkdtemp(prefix="bvh-p03-template-"))
        conn = schema.open_control(root / "control.db", create=True)
        (root / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        incidents_migrate.import_json(conn)
        conn.close()
        _TEMPLATE.append(root)
    return _TEMPLATE[0]


class Clock:
    def __init__(self, now=None):
        self.now = float(time.time() if now is None else now)
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += float(seconds)


class Project:
    def __init__(self, root, *, clock=None, settle_seconds=120, repo=REPO,
                 bot_account=None, owner_account="", lane=LANE):
        self.root = Path(root)
        self.db = self.root / "control.db"
        self.remote_path = self.root / "remote.json"
        self.clock = clock or Clock()
        self.root.mkdir(parents=True, exist_ok=True)
        origin = template_root()
        for name in ("control.db", "control.db-wal", "control.db-shm",
                     "incidents.json"):
            if (origin / name).exists():
                shutil.copyfile(str(origin / name), str(self.root / name))
        self.conn = schema.open_control(self.db, create=False)
        self.remote = Remote(self.remote_path, repo=repo)
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=lane,
                                               policy=POLICY)
        self.adapter = self.gate.gated_tracker(self.remote)
        self.leases = leases_module.LeaseStore(
            self.db, clock=lambda: remote_writes._iso(self.clock.now))
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=lane, policy=POLICY, repo=repo,
            bot_account=bot_account, owner_account=owner_account,
            settle_seconds=settle_seconds,
            clock=self.clock, sleep=self.clock.sleep, lease_store=self.leases)

    def writer_for(self, *, lane=LANE, settle_seconds=None, clock=None):
        return remote_writes.RemoteWriter(
            self.db, lane=lane, policy=POLICY, repo=REPO,
            settle_seconds=settle_seconds or 120,
            clock=clock or self.clock,
            sleep=(clock or self.clock).sleep, lease_store=self.leases)

    def close(self):
        for handle in (self.writer, self.leases, self.conn):
            try:
                handle.close()
            except Exception:
                pass


def send(writer, adapter, *, key=None, body="a note", kind="comment",
         target="PROJ-1", ttl_seconds=60, call=None, expected_version=None):
    if call is None:
        def call(gated, intent_key):
            return gated.comment(target, remote_writes.body_with_key(
                body, intent_key), intent_key)

    options = {}
    if kind == "field_write":
        options.update(expected_version=expected_version,
                       key_placement="field:assignment")
    return writer.send(adapter, call, kind=kind, target=target, body=body,
                       key=key, ttl_seconds=ttl_seconds, **options)


class _Base(unittest.TestCase):
    def setUp(self):
        remote_writes._CALLS.clear()
        remote_writes._LEFTOVERS.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p03-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = Project(self.tmp)
        self.addCleanup(self.project.close)


class TheWindow(_Base):
    """r27 (1): the window covers a request STILL UNDER WAY, in a sweep too."""

    class Late(Remote):
        """The platform writes the comment after the client's timeout."""

        def __init__(self, path, **kwargs):
            super().__init__(path, **kwargs)
            self.calls = 0
            self.pending = None

        def comment(self, ticket, body, intent_key):
            self.calls += 1
            self.pending = (ticket, body, intent_key)
            raise TimeoutError("the client gave up waiting")

        def land(self):
            super().comment(*self.pending)
            self.pending = None

    def test_a_write_that_lands_after_the_timeout_is_never_doubted_into_a_resend(self):
        late = self.Late(self.project.remote_path)
        adapter = self.project.gate.gated_tracker(late)
        first = send(self.project.writer, adapter, key="bvh:late")
        self.assertNotEqual(first.intent.state, "CONFIRMED", first.why)
        # a tick's sweep runs five seconds later: the request may still land
        self.project.clock.now += 5
        outcomes = self.project.writer.reconcile(adapter)
        self.assertEqual([one.result.outcome for one in outcomes if one.result],
                         ["OUTCOME_UNKNOWN"], [one.why for one in outcomes])
        # the platform's write lands, and the second send reads it, never writes
        late.land()
        again = send(self.project.writer, adapter, key="bvh:late")
        self.assertEqual(again.intent.state, "CONFIRMED", again.why)
        self.assertEqual(late.calls, 1, "the comment was sent twice")


class OwnLeaseTest(_Base):
    """1: every call takes its own lease; a live lease is lease_held."""

    def test_a_second_writer_of_the_same_lane_is_lease_held(self):
        second = self.project.writer_for()
        self.addCleanup(second.close)
        with self.project.writer.holding():
            with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
                send(second, self.project.adapter)
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
        self.assertEqual(self.project.remote.objects(), {})

    def test_two_sends_do_not_reuse_one_lease(self):
        self.project.remote.silent = True
        send(self.project.writer, self.project.adapter, key="bvh:one")
        self.project.clock.now += 200
        self.project.writer.reconcile(self.project.adapter)
        send(self.project.writer, self.project.adapter, key="bvh:one")
        self.assertEqual(self.project.leases.held(scope=REPO), [])

    def test_a_dead_lane_lease_is_reclaimed_by_the_next_writer(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        ident = ifc.ProcessIdentity(dead.pid, "1")
        self.project.leases.acquire_remote_write(REPO, "s1/dead", (ident,), 1)
        self.project.clock.now += 5
        send(self.project.writer_for(lane="s1/b"), self.project.adapter)
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_a_killed_writers_lease_is_reclaimed_before_its_end(self):
        """LED-4 R24: the restart's one lookup does not wait out the lease.

        A governor killed inside a write leaves a remote-write lease with a
        minute left. Its owner is shown dead (the pid plus its creation time),
        so the next writer reclaims it at once: an end time in the future is not
        a live owner, and only a living process (or a descendant) is
        `lease_held`.
        """
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        ident = ifc.ProcessIdentity(dead.pid, "1")
        lease = self.project.leases.acquire_remote_write(
            REPO, "governor/dead", (ident,), 600)
        self.assertEqual(lease.state, "held")
        self.project.clock.now += 5
        outcome = send(self.project.writer_for(lane="s1/b"),
                       self.project.adapter, key="bvh:killed-lease")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertEqual(self.project.writer_for(lane="s1/b").result(
            outcome.intent.intent_id).outcome, "LANDED")
        state = [row for row in self.project.leases.held(scope=REPO)
                 if row.lease_id == lease.lease_id]
        self.assertEqual(state, [], "the killed writer's lease still stands")


class ReturnMarkTest(_Base):
    """2: written_at is set when the call returns; a kill has no mark."""

    def test_the_mark_is_set_after_the_call_returns(self):
        marker = {}

        def call(gated, intent_key):
            marker["start"] = self.project.clock.now
            self.project.clock.now += 130
            return gated.comment("PROJ-1", "a note\n" + intent_key, intent_key)

        self.project.writer.send(
            self.project.adapter, call, kind="comment", target="PROJ-1",
            body="a note", key="bvh:ret")
        result = self.project.writer.result(
            self.project.writer.intent_by_key("bvh:ret").intent_id)
        self.assertGreaterEqual(remote_writes._epoch(result.written_at),
                                int(marker["start"]) + 130)

    def test_a_kill_leaves_no_mark_and_the_first_reconcile_only_marks(self):
        intent, mode, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key="bvh:kill",
            body="a note")
        with self.project.writer.holding() as lease:
            claimed = self.project.writer.claim(intent, lease)
        self.assertIsNone(self.project.writer.result(
            claimed.intent_id).written_at)
        self.project.clock.now += 1000
        first = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(first[0].intent.state, "OUTCOME_UNKNOWN")
        self.assertIsNotNone(self.project.writer.result(
            claimed.intent_id).written_at)
        self.project.clock.now += 130
        second = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(second[0].result.outcome, "NOT_FOUND")


class WithdrawTest(_Base):
    """3: withdraw only when no adapter method was entered."""

    def test_a_second_part_refused_after_the_first_left_is_not_withdrawn(self):
        def two_parts(gated, intent_key):
            gated.comment("PROJ-1", remote_writes.body_with_key(
                "a note", intent_key), intent_key)
            gated.comment("PROJ-1", "\ud800", intent_key)

        outcome = self.project.writer.send(
            self.project.adapter, two_parts, kind="comment", target="PROJ-1",
            body="a note", key="bvh:two")
        self.assertEqual(len(self.project.remote.objects()), 1)
        self.assertNotEqual(outcome.intent.state, "INTENDED")
        self.assertIn("raised", outcome.why)
        self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_a_second_part_with_other_content_is_doubt(self):
        def two_parts(gated, intent_key):
            gated.comment("PROJ-1", "another body\n" + intent_key, intent_key)
            gated.comment("PROJ-1", "\ud800", intent_key)

        outcome = self.project.writer.send(
            self.project.adapter, two_parts, kind="comment", target="PROJ-1",
            body="a note", key="bvh:other")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("content differs", outcome.why)
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_a_gate_refusal_withdraws_and_a_retry_needs_no_reconcile(self):
        broken = outbound_gate.OutboundGate(
            conn=self.project.conn, lane=LANE,
            policy={"scan": "nonsense"}).gated_tracker(self.project.remote)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            send(self.project.writer, broken, key="bvh:gate")
        self.assertIn(caught.exception.code, outbound_gate.CODES)
        intent = self.project.writer.intent_by_key("bvh:gate")
        self.assertEqual(intent.state, "INTENDED")
        self.assertIsNone(self.project.writer.result(intent.intent_id))
        retry = send(self.project.writer, self.project.adapter, key="bvh:gate")
        self.assertEqual(retry.intent.state, "CONFIRMED")

    def test_lane_blocked_and_text_invalid_are_documented_refusals(self):
        for code in ("lane_blocked", "text_invalid"):
            with self.subTest(code=code):
                refusal = remote_writes.RemoteWriteRefused("send", code, "x")
                self.assertEqual(refusal.code, code)


class KindTableTest(_Base):
    """4: one table in the code; every kind goes through once and confirms."""

    def test_the_table_covers_the_frozen_vocabulary(self):
        self.assertEqual(set(remote_writes.KIND_TABLE),
                         set(schema.REMOTE_WRITE_KINDS))

    def test_every_kind_of_the_vocabulary_ends_confirmed(self):
        for kind in remote_writes.KINDS:
            with self.subTest(kind=kind):
                self.one_kind(kind)

    def one_kind(self, kind):
        case = self.project
        tracker = adapter_doubles.StrictTracker()
        host = adapter_doubles.StrictCodeHost()
        seed = host.contract_seed()
        key = "bvh:k-" + kind
        target = adapter_doubles.TICKET
        body = "a note"

        if kind in ("comment", "prompt", "anchor_post", "page"):
            adapter = case.gate.gated_tracker(tracker)

            def call(a, k):
                return a.comment(target, remote_writes.body_with_key(
                    "a note", k), k)
        elif kind == "plan_publish":
            adapter = case.gate.gated_tracker(tracker)

            def call(a, k):
                return a.publish_plan(
                    target, ifc.PlanView(locator="comment:1", digest="d",
                                         version="v1"), "v1", k)
        elif kind == "field_write":
            adapter = case.gate.gated_tracker(tracker)
            body = "a note"
            version = tracker.read_field(target, "assignment").version

            def call(a, k):
                return a.set_field(target, "assignment", "a note", version, k)
        elif kind == "push":
            target = "s1/feature"
            adapter = case.gate.gated_code_host(host)

            def call(a, k):
                return a.create_branch("s1/feature", seed["head_sha"], k)
        elif kind == "status_write":
            target = "build"
            adapter = case.gate.gated_code_host(host)

            def call(a, k):
                return a.post_check(seed["base_sha"], "build", "success",
                                    "ok", k)
        elif kind in ("pr_open", "pr_merge", "approval"):
            head = "s1/head-" + kind
            host.create_branch(head, seed["head_sha"], "bvh:pre-" + kind)
            adapter = case.gate.gated_code_host(host)
            if kind == "pr_open":
                target = "the pr"

                def call(a, k):
                    return a.open_pr(head, seed["base_ref"], "a title",
                                     remote_writes.body_with_key("a note", k), k)
            else:
                number = host.open_pr(head, seed["base_ref"], "a title",
                                      "a body", "bvh:pre-pr-" + kind)
                view = host.pr_state(number)
                target = str(number)
                if kind == "pr_merge":
                    def call(a, k):
                        return a.merge(number, view.head_sha, view.base_sha,
                                       "the train merges", k)
                else:
                    def call(a, k):
                        return a.approve(number, view.head_sha, k)
        else:
            adapter = case.gate.gated_tracker(Remote(case.remote_path,
                                                     kind="custody"))

            def call(a, k):
                return a.comment(target, remote_writes.body_with_key(
                    "a note", k), k)

        options = {}
        if kind == "field_write":
            options.update(expected_version=version,
                           key_placement="field:assignment")
        outcome = case.writer.send(adapter, call, kind=kind, target=target,
                                   body=body, key=key, **options)
        self.assertEqual(outcome.intent.state, "CONFIRMED",
                         (kind, outcome.why))
        self.assertEqual(outcome.result.outcome, "LANDED", kind)

    def test_a_code_host_write_confirms_through_the_strict_double(self):
        host = adapter_doubles.StrictCodeHost()
        gated = self.project.gate.gated_code_host(host)
        seed = host.contract_seed()
        outcome = self.project.writer.send(
            gated, lambda a, k: a.create_branch("bvh/f", seed["head_sha"], k),
            kind="push", target="bvh/f", body="")
        self.assertEqual(outcome.intent.state, "CONFIRMED")

    def test_no_hash_confirms_with_the_note_and_other_content_does_not(self):
        no_hash = Remote(self.project.remote_path, give_hash=False)
        outcome = send(self.project.writer,
                       self.project.gate.gated_tracker(no_hash), key="bvh:nh")
        self.assertEqual(outcome.intent.state, "CONFIRMED")
        self.assertIn(remote_writes.NOT_COMPARED, outcome.result.read_back)
        altered = Remote(self.project.remote_path, alter=True)
        doubt = send(self.project.writer,
                     self.project.gate.gated_tracker(altered), key="bvh:alt")
        self.assertEqual(doubt.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("content differs", doubt.why)

    def test_the_wrong_remote_kind_is_doubt(self):
        remote = Remote(self.project.remote_path, kind="branch")
        outcome = send(self.project.writer,
                       self.project.gate.gated_tracker(remote), key="bvh:kind")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("remote kind", outcome.why)


def kind_case(kind, case, key):
    """(adapter, target, body, options, call, double) for one write kind.

    One entry per kind of `remote_writes.KIND_TABLE`, and the table is the
    authority: a kind it gains without a case raises here, and
    `KillAfterTheWrite` walks every kind of the table, so that kind is red. A
    kind's two adapters (a status write is a `check` on a code host and a
    `transition` on a tracker) and its two methods (an approval is approved and
    revoked) are named beside the case that shows them.
    """
    tracker = adapter_doubles.StrictTracker()
    host = adapter_doubles.StrictCodeHost()
    seed = host.contract_seed()
    target = adapter_doubles.TICKET
    body = "a note"
    options = {}
    if kind in ("comment", "prompt", "anchor_post", "page"):
        adapter, double = case.gate.gated_tracker(tracker), tracker

        def call(a, k):
            return a.comment(target, remote_writes.body_with_key(body, k), k)
    elif kind == "plan_publish":
        adapter, double = case.gate.gated_tracker(tracker), tracker

        def call(a, k):
            return a.publish_plan(
                target, ifc.PlanView(locator="comment:1", digest="d",
                                     version="v1"), "v1", k)
    elif kind == "field_write":
        adapter, double = case.gate.gated_tracker(tracker), tracker
        version = tracker.read_field(target, "assignment").version
        options = {"expected_version": version,
                   "key_placement": "field:assignment"}

        def call(a, k):
            return a.set_field(target, "assignment", body, version, k)
    elif kind == "push":
        target = "s1/feature"
        adapter, double = case.gate.gated_code_host(host), host

        def call(a, k):
            return a.create_branch(target, seed["head_sha"], k)
    elif kind == "status_write":
        target = "build"
        adapter, double = case.gate.gated_code_host(host), host

        def call(a, k):
            return a.post_check(seed["base_sha"], "build", "success", "ok", k)
    elif kind in ("pr_open", "pr_merge", "approval"):
        head = "s1/head-" + kind
        host.create_branch(head, seed["head_sha"], "bvh:pre-" + kind)
        adapter, double = case.gate.gated_code_host(host), host
        if kind == "pr_open":
            target = "the pr"

            def call(a, k):
                return a.open_pr(head, seed["base_ref"], "a title",
                                 remote_writes.body_with_key(body, k), k)
        else:
            number = host.open_pr(head, seed["base_ref"], "a title", "a body",
                                  "bvh:pre-pr-" + kind)
            view = host.pr_state(number)
            target = str(number)
            if kind == "pr_merge":
                body = "the train's batch b-1 merges this pr"

                def call(a, k):
                    return a.merge(number, view.head_sha, view.base_sha, body, k)
            else:
                def call(a, k):
                    return a.approve(number, view.head_sha, k)
    elif kind == "custody_export":
        custody = Remote(case.remote_path, kind="custody")
        adapter, double = case.gate.gated_tracker(custody), custody

        def call(a, k):
            return a.comment(target, remote_writes.body_with_key(body, k), k)
    else:
        raise LookupError("%r has no case in kind_case: the writer's table "
                          "gained a kind and this one did not" % (kind,))
    return adapter, target, body, options, call, double


def objects_under(double, key):
    """How many objects the adapter's own look-up can answer for this key."""
    if hasattr(double, "keys"):
        return len([one for one in double.keys if one == key])
    return len([one for one in double.objects().values()
                if one.get("key") == key])


def all_objects(double):
    """How many objects the adapter holds at all (a resend adds one)."""
    if hasattr(double, "keys"):
        return len(double.keys)
    return len(double.objects())


class KillAfterTheWrite(_Base):
    """LED-4: killed after each kind's write landed and before its result row.

    The kill is in-process: the write is sent through the gate, and the call
    returns into a writer that then dies — no return mark, no settle. What a
    separate process would add is only the dead owner of the lease, and that
    rule has its own nodes (`OwnLeaseTest`, `ProcessesTest`); here the lease is
    given back the way the dead-owner sweep gives it, and the rows are the
    kill's. The restart is a writer that never saw the attempt: its one lookup
    must find the object and complete the row, never send a second one.
    """

    def test_each_kind_killed_after_its_write_leaves_one_object_and_one_row(self):
        for kind in sorted(remote_writes.KIND_TABLE):
            with self.subTest(kind=kind):
                self.killed(kind)

    def killed(self, kind):
        root = Path(tempfile.mkdtemp(dir=self.tmp, prefix="kill-" + kind + "-"))
        case = Project(root)
        self.addCleanup(case.close)
        key = "bvh:killed-" + kind
        adapter, target, body, options, call, double = kind_case(kind, case, key)
        intent, mode, _ = case.writer.begin(adapter, kind, target, body=body,
                                            key=key, **options)
        self.assertEqual(mode, "new", kind)
        with case.writer.holding() as lease:
            claimed = case.writer.claim(intent, lease)
            call(adapter, claimed.key)
        row = case.writer.result(claimed.intent_id)
        self.assertIsNone(row.written_at, (kind, "a killed call has no mark"))
        self.assertEqual(row.outcome, "OUTCOME_UNKNOWN", kind)
        self.assertEqual(objects_under(double, key), 1, (kind, "one object"))
        before = all_objects(double)
        case.clock.now += 1000
        outcomes = case.writer.reconcile(adapter)
        self.assertEqual(len(outcomes), 1, (kind, outcomes))
        outcome = outcomes[0]
        self.assertEqual(outcome.intent.state, "CONFIRMED", (kind, outcome.why))
        self.assertEqual(outcome.result.outcome, "LANDED", (kind, outcome.why))
        self.assertEqual(all_objects(double), before,
                         (kind, "the restart sent nothing"))
        self.assertEqual(objects_under(double, key), 1, kind)
        intents = case.writer.intents()
        self.assertEqual(len(intents), 1, (kind, intents))
        if kind == "pr_merge":
            # the landed merge is attributed to the batch's own entry: the
            # completed row and its remote object name the PR the batch merges
            number = int(target)
            self.assertEqual(intents[0].target, str(number), kind)
            self.assertEqual(outcome.result.remote_id, str(number), kind)
            self.assertEqual(double.prs[number].state, "merged", kind)


    def test_the_trackers_status_kind_confirms_on_its_transition(self):
        """A status write on a tracker is a `transition` (KIND_TABLE's other
        column); killed after it landed, the restart reads the key and confirms."""
        root = Path(tempfile.mkdtemp(dir=self.tmp, prefix="kill-transition-"))
        case = Project(root)
        self.addCleanup(case.close)
        tracker = adapter_doubles.StrictTracker()
        adapter = case.gate.gated_tracker(tracker)
        key = "bvh:killed-transition"
        intent, _, _ = case.writer.begin(
            adapter, "status_write", adapter_doubles.TICKET, body="CODING",
            key=key, state_before="In Progress")
        with case.writer.holding() as lease:
            claimed = case.writer.claim(intent, lease)
            adapter.transition(adapter_doubles.TICKET, "CODING", "src",
                               claimed.key)
        case.clock.now += 1000
        outcomes = case.writer.reconcile(adapter)
        self.assertEqual(outcomes[0].intent.state, "CONFIRMED", outcomes[0].why)
        self.assertEqual(tracker.tickets[adapter_doubles.TICKET].state, "CODING")
        self.assertEqual(objects_under(tracker, key), 1)

    def test_the_revokes_landed_write_is_an_absence_never_a_confirmation(self):
        """The approval kind's other method: a revoke leaves no object to find.

        `revoke_approval` answers a delivery and the host indexes no key for it
        (the approval is gone, and the interface has no revoke object), so after
        the kill the restart's lookup misses. The writer must not call that
        landed: the row is in doubt at once and NOT_FOUND only after the settle
        window — "the key may be written again", which for a revoke is the same
        one act, never a second approval.
        """
        root = Path(tempfile.mkdtemp(dir=self.tmp, prefix="kill-revoke-"))
        case = Project(root)
        self.addCleanup(case.close)
        host = adapter_doubles.StrictCodeHost()
        seed = host.contract_seed()
        head = "s1/head-revoke"
        host.create_branch(head, seed["head_sha"], "bvh:pre-revoke")
        number = host.open_pr(head, seed["base_ref"], "a title", "a body",
                              "bvh:pre-pr-revoke")
        view = host.pr_state(number)
        host.approve(number, view.head_sha, "bvh:pre-approve")
        adapter = case.gate.gated_code_host(host)
        key = "bvh:killed-revoke"
        intent, _, _ = case.writer.begin(adapter, "approval", str(number),
                                         body="", key=key)
        with case.writer.holding() as lease:
            claimed = case.writer.claim(intent, lease)
            adapter.revoke_approval(number, claimed.key)
        self.assertEqual(objects_under(host, key), 0,
                         "a revoke leaves no object this key can be found by")
        case.clock.now += 1000
        first = case.writer.reconcile(adapter)
        self.assertEqual(first[0].intent.state, "OUTCOME_UNKNOWN", first[0].why)
        case.clock.now += 200
        second = case.writer.reconcile(adapter)
        self.assertNotEqual(second[0].intent.state, "CONFIRMED", second[0].why)
        self.assertEqual(second[0].result.outcome, "NOT_FOUND", second[0].why)
        self.assertEqual(objects_under(host, key), 0, "no object appeared")


class RestoredLease(_Base):
    """A restored store's row-less lease: held before its end, the ordinary rule after.

    `backup.restore` drops a copy's process rows (the source machine's), so the
    owner's death cannot be shown here. Before the lease's end the writer must
    not take the repo — `lease_held` — and past its end the expiry is the
    evidence: the ordinary reclaim applies, or a restored store could never
    write again (`holding` always asked the dead-owner rule, and that refuses a
    lease without a row even after its end).
    """

    def _row_less_lease(self, *, ttl=60, processes=()):
        lease = self.project.leases.acquire_remote_write(
            REPO, "governor/elsewhere", processes, ttl)
        # the restore's act (`backup._forget_lease_processes`)
        self.project.conn.execute("DELETE FROM lease_processes")
        self.project.conn.commit()
        return lease

    def test_before_the_end_held_and_after_it_the_write_goes_out(self):
        self._row_less_lease()
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            with self.project.writer.holding():
                pass
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD,
                         caught.exception.detail)
        self.project.clock.now += 61
        outcome = send(self.project.writer, self.project.adapter,
                       key="bvh:restored-lease")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertEqual(outcome.result.outcome, "LANDED", outcome.why)

    def test_a_living_owner_past_its_end_is_still_refused(self):
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(30)"])
        self.addCleanup(child.kill)
        created = ifc.process_creation_time(child.pid)
        self.assertIsNotNone(created)
        ident = ifc.ProcessIdentity(child.pid, created)
        self.project.leases.acquire_remote_write(REPO, "governor/living",
                                                 (ident,), 60)
        self.project.clock.now += 61
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            with self.project.writer.holding():
                pass
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD,
                         caught.exception.detail)
        self.assertIn("lease_child_alive", caught.exception.detail)


class SameKeyTest(_Base):
    """F: one key, one write — other content, kind or target is refused."""

    def test_another_target_under_one_key_is_refused(self):
        send(self.project.writer, self.project.adapter, key="bvh:one")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            send(self.project.writer, self.project.adapter, key="bvh:one",
                 target="PROJ-2")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_a_key_with_nothing_after_the_prefix_is_refused(self):
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            send(self.project.writer, self.project.adapter, key="bvh:")
        self.assertEqual(caught.exception.code, ifc.INTENT_KEY_REQUIRED)

    def test_a_write_through_an_ungated_adapter_is_policy_refused(self):
        plain = self.project.remote
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            send(self.project.writer, plain, key="bvh:ungated")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(self.project.remote.objects(), {})

    def test_another_kind_under_one_key_is_refused(self):
        send(self.project.writer, self.project.adapter, key="bvh:one")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            send(self.project.writer, self.project.adapter, key="bvh:one",
                 kind="status_write")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)

    def test_the_same_write_returns_the_stored_result(self):
        first = send(self.project.writer, self.project.adapter, key="bvh:same")
        again = send(self.project.writer, self.project.adapter, key="bvh:same")
        self.assertFalse(again.sent)
        self.assertEqual(again.intent.state, "CONFIRMED")
        self.assertEqual(again.result.remote_id, first.result.remote_id)
        self.assertEqual(len(self.project.remote.objects()), 1)


class ReleaseTest(_Base):
    """5: a busy release is retried, and a leftover is released next call."""

    def test_a_busy_release_is_retried_then_released_at_the_next_call(self):
        writer = self.project.writer
        real = self.project.leases.release
        calls = {"n": 0}

        def failing(*args, **kwargs):
            calls["n"] += 1
            raise ifc.InterfaceRefused("LeaseStore", "release", ifc.LOCK_HELD)

        self.project.leases.release = failing
        try:
            outcome = send(writer, self.project.adapter, key="bvh:rel")
        finally:
            self.project.leases.release = real
        self.assertEqual(outcome.intent.state, "CONFIRMED")
        self.assertGreaterEqual(calls["n"], remote_writes.RELEASE_ATTEMPTS)
        self.assertEqual(len(remote_writes._LEFTOVERS), 1,
                         "the release was forgotten")
        send(writer, self.project.adapter, key="bvh:rel2")
        self.assertEqual(remote_writes._LEFTOVERS, [],
                         "the leftover was kept")
        self.assertEqual(self.project.leases.held(scope=REPO), [])

    def test_settle_seconds_under_thirty_is_refused(self):
        for value in (0, 29, float("nan"), float("inf"), "120"):
            with self.subTest(value=value):
                with self.assertRaises(Exception):
                    Project(Path(tempfile.mkdtemp(dir=self.tmp)),
                            settle_seconds=value)


class ProcessesTest(_Base):
    """[other]: a living process of the attempt's lease keeps the doubt."""

    HOLDER = r"""
import sys, time
root, db, intent_id, ttl = (sys.argv[1], sys.argv[2], sys.argv[3],
                            int(sys.argv[4]))
sys.path[:0] = [root + "/core", root + "/core/tests"]
import lease_store as leases_module
import remote_writes
import state_schema
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
state = state_schema.open_control(db)
leases = leases_module.LeaseStore(db)
writer = remote_writes.RemoteWriter(db, lane="s1/p03", policy=POLICY,
                                    repo="example/repo", settle_seconds=120,
                                    lease_store=leases)
intent = writer.intent(intent_id)
with writer.holding(ttl) as lease:
    writer.claim(intent, lease)
    print("ready " + lease.lease_id, flush=True)
    time.sleep(60)
"""

    def test_a_living_process_keeps_the_intent_in_doubt(self):
        intent, _, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key="bvh:proc",
            body="a note")
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", self.HOLDER, str(ROOT),
             str(self.project.db), intent.intent_id, "60"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(child.kill)
        ready = child.stdout.readline().strip()
        if not ready.startswith("ready"):
            self.fail("the holder did not start: " + child.stderr.read())
        lease_id = ready.split(" ", 1)[1]
        held = [lease for lease in self.project.leases.held(scope=REPO)
                if lease.lease_id == lease_id]
        self.assertEqual(len(held), 1, "the holder's lease is not held")
        self.project.clock.now = remote_writes._epoch(held[0].ends_at) + 5
        self.project.leases.release_overdue(lease_id, "s1/lead", "stuck", ())
        self.project.clock.now += 1000
        outcomes = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(outcomes[0].intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("lives", outcomes[0].why)
        child.kill()
        child.wait()
        child.stdout.close()
        child.stderr.close()
        self.project.clock.now += 130
        marked = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(marked[0].intent.state, "OUTCOME_UNKNOWN")
        self.project.clock.now += 130
        outcomes = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(outcomes[0].result.outcome, "NOT_FOUND")


class LookupEdgesTest(_Base):
    """The second lookup, and the lease before NOT_FOUND, decide on their own."""

    class Late(Remote):
        """The first lookup misses; the second one answers, or fails."""

        def __init__(self, *args, fail_second=False, **kwargs):
            super().__init__(*args, **kwargs)
            self.calls = 0
            self.fail_second = fail_second

        def lookup_by_key(self, intent_key):
            self.calls += 1
            if self.calls < 3:
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)
            if self.fail_second:
                raise RuntimeError("the tracker went away")
            return ifc.Found(key=intent_key, remote_id="C-late",
                             kind="comment")

    def settle_twice(self, remote):
        send(self.project.writer, self.project.gate.gated_tracker(remote),
             key="bvh:late")
        self.project.clock.now += 200
        return self.project.writer.reconcile(
            self.project.gate.gated_tracker(remote))

    def test_a_hit_of_the_second_lookup_is_doubt_not_not_found(self):
        remote = self.Late(self.project.remote_path, silent=True)
        outcomes = self.settle_twice(remote)
        self.assertEqual(outcomes[0].result.outcome, "OUTCOME_UNKNOWN")
        self.assertIn("appeared", outcomes[0].why)

    def test_a_failed_second_lookup_is_doubt_not_not_found(self):
        remote = self.Late(self.project.remote_path, silent=True,
                           fail_second=True)
        outcomes = self.settle_twice(remote)
        self.assertEqual(outcomes[0].result.outcome, "OUTCOME_UNKNOWN")
        self.assertIn("second lookup failed", outcomes[0].why)

    def test_a_lease_that_ends_before_not_found_is_doubt(self):
        def sleep_and_release(seconds):
            self.project.clock.sleep(seconds)
            for lease in self.project.leases.held(scope=REPO):
                self.project.leases.release(lease.lease_id, lease.owner_id,
                                            "the test took it away")

        self.project.writer._sleep = sleep_and_release
        self.project.remote.silent = True
        send(self.project.writer, self.project.adapter, key="bvh:gone")
        self.project.clock.now += 200
        self.project.writer.reconcile(self.project.adapter)
        intent = self.project.writer.intent_by_key("bvh:gone")
        self.assertEqual(intent.state, "OUTCOME_UNKNOWN")
        self.assertEqual(self.project.writer.result(intent.intent_id).outcome,
                         "OUTCOME_UNKNOWN")


class DoubtMessagesTest(_Base):
    """A failed listing for comments is doubt; the host is not checked."""

    def test_a_failed_comment_listing_is_doubt(self):
        class NoList(Remote):
            def read_comments(self, ticket):
                raise TimeoutError("listing failed")

        outcome = send(self.project.writer,
                       self.project.gate.gated_tracker(
                           NoList(self.project.remote_path)), key="bvh:fl")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_a_host_is_not_checked(self):
        host = adapter_doubles.StrictCodeHost()
        findings = self.project.writer.drift(
            self.project.gate.gated_code_host(host), "integration/s1")
        self.assertEqual([found.kind for found in findings],
                         ["listing:not-checked"])

    def test_an_empty_listing_is_read_unless_a_row_contradicts_it(self):
        # R11 (S2-P01-B, rule 3): an empty listing is an honest ticket with no
        # comments and counts as read; the store's own written row contradicts
        # it, and then it is not read — the two are told apart, not merged
        class Empty(Remote):
            def read_comments(self, ticket):
                return []

        writer = self.project.writer
        gate = self.project.gate
        self.assertEqual(
            writer.drift(gate.gated_tracker(Empty(self.project.remote_path)),
                         "PROJ-1"), [])
        adapter = gate.gated_tracker(Empty(self.project.remote_path))
        writer.send(adapter,
                    lambda gated, key: gated.comment(
                        "PROJ-1", remote_writes.body_with_key("a note", key),
                        key),
                    kind="comment", target="PROJ-1", body="a note",
                    ticket_key="PROJ-1")
        findings = writer.drift(
            gate.gated_tracker(Empty(self.project.remote_path)), "PROJ-1")
        self.assertEqual([found.kind for found in findings],
                         ["listing:emptied"])


class Drift(_Base):
    def test_an_unattributed_write_is_flagged(self):
        honest = send(self.project.writer, self.project.adapter)
        raw_key = "bvh:rw-" + uuid.uuid4().hex[:12]
        self.project.remote.comment("PROJ-1", "raw tool\n" + raw_key, raw_key)
        findings = self.project.writer.drift(self.project.adapter, "PROJ-1")
        keys = [found.key for found in findings]
        self.assertIn(raw_key, keys)
        self.assertNotIn(honest.intent.key, keys)

    def test_adopt_refuses_an_object_whose_hash_was_not_read(self):
        remote = Remote(self.project.remote_path, give_hash=False)
        adapter = self.project.gate.gated_tracker(remote)
        remote.comment("PROJ-1", "raw\nbvh:rw-nohash", "bvh:rw-nohash")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.adopt(adapter, "bvh:rw-nohash", "PROJ-1",
                                      "the-owner", "a drill")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("content hash was not read", str(caught.exception))
        self.assertIsNone(self.project.writer.intent_by_key("bvh:rw-nohash"))

    def test_two_objects_with_one_key_are_reported(self):
        key = "bvh:dd"
        self.project.writer.begin(self.project.adapter, "comment", "PROJ-1",
                                  key=key, body="a note")
        for _ in (1, 2):
            self.project.remote.comment("PROJ-1", "a note\n" + key, key)
        kinds = [found.kind for found in self.project.writer.drift(
            self.project.adapter, "PROJ-1")]
        self.assertIn("comment:duplicate", kinds)

    def test_a_keyless_persons_comment_is_ordinary_and_the_bots_is_drift(self):
        project = Project(Path(tempfile.mkdtemp(dir=self.tmp)),
                          bot_account="harness-bot")
        self.addCleanup(project.close)

        class Authors(Remote):
            def read_comments(self, ticket):
                return [ifc.Comment(comment_id="C-1", author_id="a person",
                                    at="t", body="a question", key=None),
                        ifc.Comment(comment_id="C-2",
                                    author_id="harness-bot", at="t",
                                    body="from the bot", key=None)]

        findings = project.writer.drift(
            project.gate.gated_tracker(Authors(project.remote_path)),
            "PROJ-1")
        self.assertEqual([(found.remote_id, found.kind) for found in findings],
                         [("C-2", "comment:no-key")])

    def test_the_adapters_own_account_is_the_bots_no_config_word(self):
        """LED-4#0: no production writer sets `bot_account`; the adapter states it.

        The identity is the account the tracker is authenticated as, asked once
        per process on the shipped adapter, so nothing is read again per tick.
        """
        project = Project(Path(tempfile.mkdtemp(dir=self.tmp)))
        self.addCleanup(project.close)

        class Stated(Remote):
            asked = 0

            def read_comments(self, ticket):
                return [ifc.Comment(comment_id="C-1", author_id="a person",
                                    at="t", body="a question", key=None),
                        ifc.Comment(comment_id="C-2", author_id="harness-bot",
                                    at="t", body="ours", key=None)]

            def principal_account(self):
                Stated.asked += 1
                return "harness-bot"

        findings = project.writer.drift(
            project.gate.gated_tracker(Stated(project.remote_path)), "PROJ-1")
        self.assertEqual([(found.remote_id, found.kind) for found in findings],
                         [("C-2", "comment:no-key")])

    def test_an_account_that_cannot_be_read_is_not_checked_never_nothing(self):
        """LED-4#0: an unreadable identity is named, never "nothing found"."""
        project = Project(Path(tempfile.mkdtemp(dir=self.tmp)))
        self.addCleanup(project.close)

        class Unknown(Remote):
            def read_comments(self, ticket):
                return [ifc.Comment(comment_id="C-1", author_id="someone",
                                    at="t", body="a question", key=None)]

            def principal_account(self):
                return ""

        findings = project.writer.drift(
            project.gate.gated_tracker(Unknown(project.remote_path)), "PROJ-1")
        self.assertEqual([found.kind for found in findings],
                         ["comment:identity-unknown"])

    def test_a_shared_login_flags_only_its_own_account_not_other_people(self):
        """J-c (3): another person's keyless comment is ordinary, no state.

        The credential is the owner's own account; only a keyless object whose
        author **is** that account is unattributable.
        """
        project = Project(Path(tempfile.mkdtemp(dir=self.tmp)),
                          owner_account="harness-bot")
        self.addCleanup(project.close)

        class People(Remote):
            def read_comments(self, ticket):
                return [ifc.Comment("C-1", "a person", "t", body="a question",
                                    key=None),
                        ifc.Comment("C-2", "another person", "t", body="hi",
                                    key=None)]

            def principal_account(self):
                return "harness-bot"

        findings = project.writer.drift(
            project.gate.gated_tracker(People(project.remote_path)), "PROJ-1")
        self.assertEqual(findings, [], findings)

    def test_a_shared_login_is_one_state_not_a_finding_per_comment(self):
        """LED-4#0 (r24): the credential is the owner's own account.

        Every ordinary comment the owner writes is keyless, so a finding per
        object would flag the owner's own words — one named state instead.
        """
        project = Project(Path(tempfile.mkdtemp(dir=self.tmp)),
                          owner_account="harness-bot")
        self.addCleanup(project.close)

        class Shared(Remote):
            def read_comments(self, ticket):
                return [ifc.Comment("C-1", "harness-bot", "t", body="one",
                                    key=None),
                        ifc.Comment("C-2", "harness-bot", "t", body="two",
                                    key=None),
                        ifc.Comment("C-3", "a person", "t", body="q",
                                    key=None)]

            def principal_account(self):
                return "harness-bot"

        findings = project.writer.drift(
            project.gate.gated_tracker(Shared(project.remote_path)), "PROJ-1")
        self.assertEqual([(found.remote_id, found.kind) for found in findings],
                         [("", "comment:owner-account")])
        self.assertIn("writes with the owner's account", findings[0].why)


class Crash(_Base):
    """A kill at every point leaves one object and one completed row."""

    CHILD = r"""
import os, sys
root, db, remote_path, key, kill_at, now = (sys.argv[1], sys.argv[2],
                                            sys.argv[3], sys.argv[4],
                                            int(sys.argv[5]), float(sys.argv[6]))
sys.path[:0] = [root + "/core", root + "/core/tests"]
import hashlib, json, uuid
import interfaces as ifc
import lease_store as leases_module
import outbound_gate
import remote_writes
import state_schema
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
class Remote:
    def objects(self):
        return json.loads(open(remote_path, encoding="utf-8").read())             if os.path.exists(remote_path) else {}
    def comment(self, ticket, body, intent_key):
        objects = self.objects()
        remote_id = "C-" + uuid.uuid4().hex[:8]
        objects[remote_id] = {"remote_id": remote_id, "key": intent_key,
                              "ticket": ticket, "body": body, "kind": "comment"}
        temporary = remote_path + ".tmp"
        open(temporary, "w", encoding="utf-8").write(
            json.dumps(objects, sort_keys=True))
        os.replace(temporary, remote_path)
        return ifc.Delivery("written", key=intent_key, remote_id=remote_id,
                            read_back=body)
    def lookup_by_key(self, intent_key):
        for remote_id, entry in self.objects().items():
            if entry.get("key") == intent_key:
                return ifc.Found(key=intent_key, remote_id=remote_id,
                                 kind=entry.get("kind", "comment"),
                                 body_hash=hashlib.sha256(
                                     entry.get("body", "").encode()).hexdigest())
        raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING)
    def read_comments(self, ticket):
        return [ifc.Comment(comment_id=remote_id, author_id="a person", at="t",
                            body=entry.get("body"), key=entry.get("key"))
                for remote_id, entry in self.objects().items()
                if entry.get("ticket") == ticket]
    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=0)
    def list_ready(self, query):
        return []
    def read_plan(self, key):
        return ifc.PlanView(locator="comment:1", digest="d", version="v1")
    def validate_delivery(self, key, expected):
        return expected
state = state_schema.open_control(db)
gate = outbound_gate.OutboundGate(conn=state, lane="s1/p03", policy=POLICY)
remote = Remote()
adapter = gate.gated_tracker(remote)
clock = lambda: now
leases = leases_module.LeaseStore(db,
                                  clock=lambda: remote_writes._iso(now))
writer = remote_writes.RemoteWriter(db, lane="s1/p03", policy=POLICY,
                                    repo="example/repo", settle_seconds=30,
                                    clock=clock, sleep=lambda s: None,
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
with writer.holding() as lease:
    intent = writer.claim(intent, lease)
    if kill_at == 2:
        os._exit(9)
    try:
        call(adapter, intent.key)
    except Exception:
        pass
    if kill_at == 3:
        os._exit(9)
    writer._held_owner = lease.owner_id
    try:
        writer._returned(intent)
        if kill_at == 4:
            os._exit(9)
        writer.settle(adapter, intent, lease)
    finally:
        writer._held_owner = None
print(intent.key)
"""

    def child(self, case, kill_at, key):
        return subprocess.Popen(
            [sys.executable, "-B", "-c", self.CHILD, str(ROOT),
             str(case.db), str(case.remote_path), key, str(kill_at),
             repr(case.clock.now)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_one_remote_object_and_one_completed_row(self):
        points = (0, 1, 2, 3, 4)
        cases, children = {}, {}
        for kill_at in points:
            root = Path(tempfile.mkdtemp(dir=self.tmp, prefix="case-%d-"
                                         % kill_at))
            case = Project(root)
            self.addCleanup(case.close)
            key = "bvh:rw-" + uuid.uuid4().hex[:12]
            cases[kill_at] = (case, key)
            children[kill_at] = self.child(case, kill_at, key)
        for kill_at, child in children.items():
            _out, err = child.communicate(timeout=120)
            self.assertEqual(child.returncode, 9, (kill_at, err))
        for kill_at in points:
            with self.subTest(kill_at=kill_at):
                case, key = cases[kill_at]
                case.clock.now += 1000
                case.writer.reconcile(case.adapter)
                case.clock.now += 130
                case.writer.reconcile(case.adapter)
                if kill_at <= 2:
                    send(case.writer, case.adapter, key=key)
                intents = case.writer.intents()
                self.assertEqual(len(intents), 1, (kill_at, intents))
                self.assertEqual(intents[0].state, "CONFIRMED",
                                 (kill_at, intents[0].state))
                result = case.writer.result(intents[0].intent_id)
                self.assertEqual(result.outcome, "LANDED", kill_at)
                self.assertEqual(len(case.remote.objects()), 1,
                                 (kill_at, case.remote.objects()))


class ContractTest(_Base):
    def run_leg(self, interface, double):
        project = self.project

        def factory():
            contract_suite.seed(project.conn)
            inner = double()
            gate = outbound_gate.OutboundGate(conn=project.conn, lane=LANE,
                                              policy=POLICY)
            proxy = (gate.gated_code_host(inner) if interface == "CodeHost"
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

    def test_the_gated_code_host_meets_the_frozen_contract(self):
        self.run_leg("CodeHost", adapter_doubles.StrictCodeHost)

    def test_the_gated_tracker_adapter_meets_the_frozen_contract(self):
        self.run_leg("TrackerAdapter", adapter_doubles.StrictTracker)


class Round4Test(_Base):
    """The five blockers and six should-fix items of round 4, one test each."""

    def settle_with(self, key, body="a note"):
        intent, _, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key=key, body=body)
        return intent

    def to_not_found(self, key):
        intent = self.settle_with(key)
        with self.project.writer.holding() as lease:
            self.project.writer._held_owner = lease.owner_id
            try:
                claimed = self.project.writer.claim(intent, lease)
                self.project.writer._returned(claimed)
            finally:
                self.project.writer._held_owner = None
        self.project.clock.now += 200
        with self.project.writer.holding() as lease:
            self.project.writer._held_owner = lease.owner_id
            try:
                outcome = self.project.writer.settle(
                    self.project.adapter,
                    self.project.writer.intent(claimed.intent_id), lease)
                self.assertEqual(outcome.result.outcome, "NOT_FOUND",
                                 outcome.why)
            finally:
                self.project.writer._held_owner = None

    # 1 [listing_sees]
    def test_the_listing_showing_it_is_doubt_not_not_found(self):
        class Listed(Remote):
            def read_comments(self, ticket):
                return [ifc.Comment(comment_id="C-1", author_id="a person",
                                    at="t", body="a note", key="bvh:listed")]

        outcome = send(self.project.writer,
                       self.project.gate.gated_tracker(
                           Listed(self.project.remote_path, silent=True)),
                       key="bvh:listed")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("the listing shows it", outcome.why)
        self.assertEqual(self.project.writer.result(
            outcome.intent.intent_id).outcome, "OUTCOME_UNKNOWN")

    def test_the_listing_on_the_second_look_stops_not_found(self):
        key = "bvh:late-listing"

        class LateListing(Remote):
            answer = False
            lookups = 0

            def lookup_by_key(self, intent_key):
                LateListing.lookups += 1
                if LateListing.lookups >= 2:
                    LateListing.answer = True
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, ticket):
                if not LateListing.answer:
                    return []
                return [ifc.Comment(comment_id="C-1", author_id="a person",
                                    at="t", body="a note", key=key)]

        remote = LateListing(self.project.remote_path, silent=True)
        send(self.project.writer, self.project.gate.gated_tracker(remote),
             key=key)
        self.project.clock.now += 200
        outcomes = self.project.writer.reconcile(
            self.project.gate.gated_tracker(remote))
        self.assertEqual(outcomes[0].result.outcome, "OUTCOME_UNKNOWN")
        self.assertIn("the listing shows it", outcomes[0].why)

    # 2 [samethread]
    def test_a_thread_inside_the_call_keeps_the_own_process_living(self):
        intent = self.settle_with("bvh:thread")
        with self.project.writer.holding() as lease:
            self.project.writer.claim(intent, lease)
            stored = self.project.writer.intent(intent.intent_id)
            self.assertTrue(stored.body_ref.startswith("lease:"))
            self.assertFalse(self.project.writer._lease_process_lives(stored))
            with remote_writes._in_call(stored, lease):
                self.assertTrue(
                    self.project.writer._lease_process_lives(stored),
                    "the own process reads dead while a thread is in the call")
            self.assertFalse(self.project.writer._lease_process_lives(stored))

    # 3 [closure]
    def test_a_call_that_used_another_adapter_is_doubt(self):
        other = self.project.gate.gated_tracker(
            Remote(self.project.remote_path))

        def uses_another(gated, intent_key):
            return other.comment("PROJ-1", remote_writes.body_with_key(
                "a note", intent_key), intent_key)

        outcome = self.project.writer.send(
            self.project.adapter, uses_another, kind="comment",
            target="PROJ-1", body="a note", key="bvh:other-adapter")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("without entering", outcome.why)
        self.assertEqual(len(self.project.remote.objects()), 1)

    def test_a_plain_exception_before_entry_is_doubt_not_withdrawn(self):
        def explodes(gated, intent_key):
            raise ValueError("not the gate's refusal")

        outcome = self.project.writer.send(
            self.project.adapter, explodes, kind="comment", target="PROJ-1",
            body="a note", key="bvh:plain")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertNotEqual(outcome.intent.state, "INTENDED")
        self.assertIn("raised", outcome.why)

    # 4 [transition]
    def test_a_transition_that_landed_while_the_search_lags_is_sent_once(self):
        """S6-B's finding: the state is read, so a lagging search is not absence.

        The tracker moves the ticket into the state and its comment listing and
        its search both lag past the settle window. Without the ticket's state in
        the reading, the write is "absent" and goes out a second time.
        """
        tracker = adapter_doubles.StrictTracker()
        transitions = []

        class Lags(adapter_doubles.StrictTracker):
            def transition(self, key, state, source_id, intent_key):
                transitions.append((key, state))
                result = super().transition(key, state, source_id, intent_key)
                # the search and the listing do not show it yet, at all
                self.keys.pop(intent_key, None)
                self.comments.pop(key, None)
                return result

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, key):
                return []

        lags = Lags()
        adapter = self.project.gate.gated_tracker(lags)

        def call(gated, intent_key):
            return gated.transition("PROJ-1", "VERIFY", "github:comment:1",
                                    intent_key)

        outcome = self.project.writer.send(adapter, call, kind="status_write",
                                           target="PROJ-1", body="VERIFY",
                                           key="bvh:lags", ttl_seconds=60)
        self.assertEqual(len(transitions), 1,
                         "the transition was sent twice")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN", outcome.why)
        self.assertIn("VERIFY", outcome.why)
        self.assertEqual(lags.read_ticket("PROJ-1").state, "VERIFY")

    def test_a_status_write_reads_the_listing_before_calling_it_absent(self):
        """The listing check on KIND_TABLE's row: a lagging search is not absence."""
        class ListingOnly(adapter_doubles.StrictTracker):
            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, key):
                return [ifc.Comment("c-1", "author-1", "t", body="VERIFY",
                                    key="bvh:listed")]

        remote = ListingOnly()
        adapter = self.project.gate.gated_tracker(remote)
        intent, mode, _ = self.project.writer.begin(
            adapter, "status_write", "PROJ-1", body="VERIFY", key="bvh:listed")
        self.assertEqual(mode, "new")
        reading = self.project.writer.look_at(adapter, intent)
        self.assertEqual(reading.verdict, "doubt",
                         "a listing that shows the key is not an absence")
        self.assertIn("listing", reading.why)

    def test_a_field_write_that_landed_before_its_note_is_landed(self):
        """W2: the field holds what we wrote; the note is a later, separate write."""
        class Fields(adapter_doubles.StrictTracker):
            def __init__(self):
                super().__init__()
                self.value = ""
                self.version = "0"
                self.writes = 0

            def set_field(self, key, field, value, expected_version, intent_key):
                self.writes += 1
                self.value = value
                self.version = "1"
                raise RuntimeError("the reply was lost, and the note with it")

            def read_field(self, key, field):
                return ifc.FieldView(self.value, self.version)

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, key):
                return []

        remote = Fields()
        adapter = self.project.gate.gated_tracker(remote)

        def call(gated, intent_key):
            return gated.set_field("PROJ-1", "assignment", "ours", "0",
                                   intent_key)

        outcome = self.project.writer.send(
            adapter, call, kind="field_write", target="PROJ-1", body="ours",
            key="bvh:landed", ttl_seconds=60, expected_version="0",
            key_placement="field:assignment")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertEqual(outcome.result.outcome, "LANDED")
        self.assertEqual(remote.writes, 1)

    def test_a_field_overwritten_by_another_is_a_settled_end_never_sent_again(self):
        """W2: our note proves the landing; another value stands, so nothing writes."""
        class Fields(adapter_doubles.StrictTracker):
            def __init__(self):
                super().__init__()
                self.value = ""
                self.version = "0"
                self.notes = []
                self.writes = 0

            def set_field(self, key, field, value, expected_version, intent_key):
                self.writes += 1
                self.notes.append(ifc.Comment("c-1", "bot", "t", body=value,
                                              key=intent_key))
                self.value = "someone else's"
                self.version = "2"
                raise RuntimeError("the reply was lost")

            def read_field(self, key, field):
                return ifc.FieldView(self.value, self.version)

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, key):
                return list(self.notes)

            def read_ticket(self, key):
                return ifc.TicketView(key, "CODING", 0)

        remote = Fields()
        adapter = self.project.gate.gated_tracker(remote)

        def call(gated, intent_key):
            return gated.set_field("PROJ-1", "assignment", "ours", "0",
                                   intent_key)

        outcome = self.project.writer.send(
            adapter, call, kind="field_write", target="PROJ-1", body="ours",
            key="bvh:mine", ttl_seconds=60, expected_version="0",
            key_placement="field:assignment")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertEqual(outcome.result.read_back, "overwritten")
        self.assertIn("LANDED AND OVERWRITTEN", outcome.why)
        self.assertEqual(remote.value, "someone else's",
                         "nobody's value is destroyed")
        again = self.project.writer.send(
            adapter, call, kind="field_write", target="PROJ-1", body="ours",
            key="bvh:mine", ttl_seconds=60, expected_version="0",
            key_placement="field:assignment")
        self.assertEqual(remote.writes, 1, "a settled overwrite was sent again")
        self.assertIn("already confirmed", again.why)

    def test_a_field_taken_without_our_note_is_a_settled_conflict(self):
        """W2: the version moved, no note of ours: NOT_LANDED_CONFLICT, never resent."""
        class Fields(adapter_doubles.StrictTracker):
            def __init__(self):
                super().__init__()
                self.version = "0"
                self.writes = 0

            def set_field(self, key, field, value, expected_version, intent_key):
                self.writes += 1
                raise RuntimeError("the reply was lost before anything landed")

            def read_field(self, key, field):
                return ifc.FieldView("someone else's", "5")

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, key):
                return []

        remote = Fields()
        adapter = self.project.gate.gated_tracker(remote)

        def call(gated, intent_key):
            return gated.set_field("PROJ-1", "assignment", "ours", "0",
                                   intent_key)

        outcome = self.project.writer.send(
            adapter, call, kind="field_write", target="PROJ-1", body="ours",
            key="bvh:taken", ttl_seconds=60, expected_version="0",
            key_placement="field:assignment")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertIn("NOT_LANDED_CONFLICT", outcome.why)
        self.assertIn("5", outcome.result.read_back)
        self.project.clock.now += 400
        self.project.writer.reconcile(adapter)
        self.assertEqual(remote.writes, 1, "a conflict was sent again")

    def test_a_caller_that_hands_in_another_version_is_refused(self):
        """W1: the key stands on the version it stored; nothing is re-based."""
        fake = adapter_doubles.StrictTracker()
        adapter = self.project.gate.gated_tracker(fake)

        def call(gated, intent_key):
            return gated.set_field("PROJ-1", "assignment", "ours", "0",
                                   intent_key)

        self.project.writer.begin(adapter, "field_write", "PROJ-1", body="ours",
                                  key="bvh:stand", expected_version="0",
                                  key_placement="field:assignment")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.begin(adapter, "field_write", "PROJ-1",
                                      body="ours", key="bvh:stand",
                                      expected_version="7",
                                      key_placement="field:assignment")
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

    def test_a_landed_field_write_without_its_note_gets_the_note_once(self):
        """W2: the note is part of settling; a second settle posts none."""
        class Fields(adapter_doubles.StrictTracker):
            def __init__(self):
                super().__init__()
                self.value = ""
                self.version = "0"
                self.notes = []
                self.posts = 0

            def set_field(self, key, field, value, expected_version, intent_key):
                self.value = value
                self.version = "1"
                raise RuntimeError("the note did not go out")

            def read_field(self, key, field):
                return ifc.FieldView(self.value, self.version)

            def comment(self, key, body, intent_key):
                self.posts += 1
                self.notes.append(ifc.Comment("c-%d" % self.posts, "bot", "t",
                                              body=body, key=intent_key))
                return ifc.Delivery("read_back", key=intent_key,
                                    remote_id="c-%d" % self.posts)

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, key):
                return list(self.notes)

            def read_ticket(self, key):
                return ifc.TicketView(key, "CODING", 0)

        remote = Fields()
        adapter = self.project.gate.gated_tracker(remote)

        def call(gated, intent_key):
            return gated.set_field("PROJ-1", "assignment", "ours", "0",
                                   intent_key)

        outcome = self.project.writer.send(
            adapter, call, kind="field_write", target="PROJ-1", body="ours",
            key="bvh:note", ttl_seconds=60, expected_version="0",
            key_placement="field:assignment")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertEqual(remote.posts, 1, "the note was not written")
        self.assertEqual([one.key for one in remote.notes], ["bvh:note"],
                         "the note carries the intent's own key")
        # a second settle posts none: the note is already there
        self.project.writer.settle(adapter, outcome.intent, None)
        self.assertEqual(remote.posts, 1, "a second settle posted a second note")

    def test_a_kill_between_the_note_and_the_row_posts_no_second_note(self):
        """W2: the note is there, the row is not; the next settle posts none."""
        class Fields(adapter_doubles.StrictTracker):
            def __init__(self):
                super().__init__()
                self.value = ""
                self.version = "0"
                self.notes = [ifc.Comment("c-1", "bot", "t", body="the field write",
                                          key="bvh:killed")]
                self.posts = 0

            def read_field(self, key, field):
                return ifc.FieldView(self.value, self.version)

            def comment(self, key, body, intent_key):
                self.posts += 1
                return ifc.Delivery("read_back", key=intent_key)

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

            def read_comments(self, key):
                return list(self.notes)

        remote = Fields()
        adapter = self.project.gate.gated_tracker(remote)
        intent, mode, _ = self.project.writer.begin(
            adapter, "field_write", "PROJ-1", body="ours", key="bvh:killed",
            expected_version="0", key_placement="field:assignment")
        self.assertEqual(mode, "new")
        remote.value, remote.version = "ours", "1"
        self.project.writer.settle(adapter, intent, None)
        self.assertEqual(remote.posts, 0,
                         "a settle posted a note that was already there")

    def test_a_caller_that_checks_the_history_itself_is_in_doubt_until_the_key(self):
        """D1: with the state rule off, a listing-only key stays in doubt, then confirms.

        The listing shows the key and the search does not yet: that is doubt, the
        same rule as with the switch on. No content check is claimed for a row
        whose content was never read; when the search answers, the write
        confirms, and the transition was made once.
        """
        class Notes(adapter_doubles.StrictTracker):
            def __init__(self):
                super().__init__()
                self.transitions = []
                self.notes = []

            def transition(self, key, state, source_id, intent_key):
                self.transitions.append(state)
                # the proof is a note comment, not the ticket's state text
                self.notes.append(ifc.Comment("n-1", "bot", "t", body=state,
                                              key=intent_key))
                return ifc.Delivery("read_back", key=intent_key)

            def lookup_by_key(self, intent_key):
                found = [one for one in self.notes if one.key == intent_key]
                if not getattr(self, "searched", False) or not found:
                    raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                               ifc.KEY_LOOKUP_MISSING)
                return ifc.Found(intent_key, found[0].comment_id, "transition")

            def read_comments(self, key):
                return list(self.notes)

        remote = Notes()
        adapter = self.project.gate.gated_tracker(remote)

        def call(gated, intent_key):
            return gated.transition("PROJ-1", "VERIFY", "src", intent_key)

        outcome = self.project.writer.send(
            adapter, call, kind="status_write", target="PROJ-1",
            body="transition: VERIFY by the lane", key="bvh:notes",
            ttl_seconds=60, call_checks_history=True)
        self.assertEqual(len(remote.transitions), 1,
                         "the transition was made twice")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN", outcome.why)
        self.assertIn("the listing shows it, the lookup does not yet",
                      outcome.why)
        self.assertEqual(outcome.result.outcome, "OUTCOME_UNKNOWN",
                         "a listing-only find is no landing")
        self.assertIsNone(outcome.intent.intended_value,
                          "no state rule is stored when the caller checks "
                          "the history itself")
        # the search catches up: the next settle confirms, and nothing is sent
        remote.searched = True
        self.project.clock.now += 400
        settled = self.project.writer.reconcile(adapter)
        self.assertEqual([one.intent.state for one in settled], ["CONFIRMED"])
        self.assertEqual(len(remote.transitions), 1,
                         "the transition was made again after the find")

    def test_the_same_write_without_the_flag_keeps_the_state_rule(self):
        class Notes(adapter_doubles.StrictTracker):
            def __init__(self):
                super().__init__()
                self.transitions = []

            def transition(self, key, state, source_id, intent_key):
                self.transitions.append(state)
                return ifc.Delivery("read_back", key=intent_key)

            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING)

        remote = Notes()
        adapter = self.project.gate.gated_tracker(remote)

        def call(gated, intent_key):
            return gated.transition("PROJ-1", "VERIFY", "src", intent_key)

        outcome = self.project.writer.send(
            adapter, call, kind="status_write", target="PROJ-1",
            body="transition: VERIFY by the lane", key="bvh:rule",
            ttl_seconds=60)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN", outcome.why)
        self.assertEqual(outcome.intent.intended_value,
                         "transition: VERIFY by the lane")

    def test_a_state_that_cannot_be_read_begins_nothing(self):
        """D2: no state before the send, no intent row, no send, plainly refused."""
        class Blind(adapter_doubles.StrictTracker):
            def read_ticket(self, key):
                raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                           ifc.ADAPTER_UNKNOWN, key)

        blind = Blind()
        adapter = self.project.gate.gated_tracker(blind)

        def call(gated, intent_key):
            return gated.transition("PROJ-1", "VERIFY", "src", intent_key)

        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.project.writer.send(adapter, call, kind="status_write",
                                     target="PROJ-1", body="VERIFY",
                                     key="bvh:blind", ttl_seconds=60)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIsNone(self.project.writer.intent_by_key("bvh:blind"),
                          "an intent was begun for a write that cannot settle")
        self.assertIsNone(blind.keys.get("bvh:blind"), "something was sent")

    def test_a_tracker_status_write_confirms_on_transition(self):
        remote = Remote(self.project.remote_path, kind="transition")
        outcome = send(self.project.writer,
                       self.project.gate.gated_tracker(remote),
                       kind="status_write", target="PROJ-1", body="CODING",
                       key="bvh:tr")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)

    # 5 [intended_found]
    def test_an_intended_intent_with_the_object_confirms_with_a_landed_row(self):
        key = "bvh:found-intended"
        intent, mode, _ = self.project.writer.begin(
            self.project.adapter, "comment", "PROJ-1", key=key, body="a note")
        self.assertEqual((mode, intent.state), ("new", "INTENDED"))
        self.assertIsNone(self.project.writer.result(intent.intent_id))
        self.project.remote.comment("PROJ-1", remote_writes.body_with_key(
            "a note", key), key)
        outcome = self.project.writer.settle(self.project.adapter, intent,
                                             None)
        self.assertEqual(outcome.intent.state, "CONFIRMED")
        self.assertEqual(self.project.writer.result(
            outcome.intent.intent_id).outcome, "LANDED")

    # 6 [busy_after]
    def test_a_store_lost_after_landing_returns_doubt(self):
        def lands_then_loses_the_store(gated, intent_key):
            result = gated.comment("PROJ-1", remote_writes.body_with_key(
                "a note", intent_key), intent_key)
            self.project.writer._conn = None
            return result

        outcome = self.project.writer.send(
            self.project.adapter, lands_then_loses_the_store, kind="comment",
            target="PROJ-1", body="a note", key="bvh:busy")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("did not take the doubt row", outcome.why)
        self.assertEqual(len(self.project.remote.objects()), 1)

    # 7 [starve]
    def test_the_sweep_settles_unsettled_first_and_not_found_last(self):
        self.to_not_found("bvh:a-settled")
        self.project.clock.now += 5
        self.settle_with("bvh:b-unsettled")
        outcomes = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual([one.intent.key for one in outcomes],
                         ["bvh:b-unsettled", "bvh:a-settled"])

    def test_the_sweep_takes_a_lease_per_intent(self):
        for index in range(3):
            self.settle_with("bvh:many-%d" % index)
        real = self.project.writer.settle

        def advancing(*args, **kwargs):
            self.project.clock.now += 40
            return real(*args, **kwargs)

        self.project.writer.settle = advancing
        outcomes = self.project.writer.reconcile(self.project.adapter)
        self.assertEqual(len(outcomes), 3)
        for outcome in outcomes:
            self.assertNotIn("refused while settling", outcome.why,
                             "one lease was shared by the sweep")

    # 8 [leftover_new_writer]
    def test_a_new_writer_releases_what_this_process_left(self):
        real = self.project.leases.release

        def failing(*args, **kwargs):
            raise ifc.InterfaceRefused("LeaseStore", "release", ifc.LOCK_HELD)

        self.project.leases.release = failing
        try:
            send(self.project.writer, self.project.adapter, key="bvh:left")
        finally:
            self.project.leases.release = real
        self.assertEqual(len(remote_writes._LEFTOVERS), 1)
        self.assertEqual(len(self.project.leases.held(scope=REPO)), 1)
        second = self.project.writer_for()
        self.addCleanup(second.close)
        with second.holding():
            pass
        self.assertEqual(remote_writes._LEFTOVERS, [])
        self.assertEqual(self.project.leases.held(scope=REPO), [])

    # 9 [ended, ttl0]
    def test_a_claim_under_an_ended_lease_is_refused(self):
        intent = self.settle_with("bvh:ended")
        with self.project.writer.holding(1) as lease:
            self.project.clock.now += 2
            with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
                self.project.writer.claim(intent, lease)
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_HELD)
        self.assertEqual(self.project.writer.intent(intent.intent_id).state,
                         "INTENDED")

    def test_a_ttl_that_is_not_a_positive_number_is_refused(self):
        for ttl in (0, -1, float("inf"), float("nan"), "60", True):
            with self.subTest(ttl=ttl):
                with self.assertRaises(remote_writes.RemoteWriteRefused):
                    send(self.project.writer, self.project.adapter,
                         key="bvh:ttl", ttl_seconds=ttl)

    # 10 [ctrlc]
    def test_a_keyboard_interrupt_after_entry_records_doubt_and_raises(self):
        def interrupted(gated, intent_key):
            gated.comment("PROJ-1", remote_writes.body_with_key(
                "a note", intent_key), intent_key)
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.project.writer.send(
                self.project.adapter, interrupted, kind="comment",
                target="PROJ-1", body="a note", key="bvh:ctrlc")
        intent = self.project.writer.intent_by_key("bvh:ctrlc")
        self.assertEqual(intent.state, "OUTCOME_UNKNOWN")
        self.assertEqual(len(self.project.remote.objects()), 1)

    # 11 the three surviving mutants
    def test_a_duplicate_listing_is_doubt(self):
        class Twice(Remote):
            def read_comments(self, ticket):
                return [ifc.Comment(comment_id="C-1", author_id="a person",
                                    at="t", body="a note", key="bvh:dup"),
                        ifc.Comment(comment_id="C-2", author_id="a person",
                                    at="t", body="a note", key="bvh:dup")]

        outcome = send(self.project.writer,
                       self.project.gate.gated_tracker(
                           Twice(self.project.remote_path, silent=True)),
                       key="bvh:dup")
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("duplicate", outcome.why)

    def test_a_claim_without_not_found_is_refused(self):
        intent = self.settle_with("bvh:claim-twice")
        with self.project.writer.holding() as lease:
            self.project.writer.claim(intent, lease)
            with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
                self.project.writer.claim(intent, lease)
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)


if __name__ == "__main__":
    unittest.main()
